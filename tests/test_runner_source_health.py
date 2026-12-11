"""Source health — a refusing price source, a degenerate basket, and a vanished sector ETF must PAGE
(docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md, R1/R2/R3/R9).

The scar: on 2026-11-15 the Tiingo plan lapsed to the free tier. For 25 completed runs (and one killed
one) the dispersion pass priced 50 symbols a night instead of ~317, ten of eleven baskets went dark, one
was scored on four names — and the run log said `dispersion: "ran"`, no fault fired, and four weekly
heartbeats read OK. Every swallow point was individually reasonable; together they were a silent no-op.

Every test here FAILS on the pre-fix runner (that is the proof the gate bites), is OFFLINE (the price /
holdings / EDGAR fetches are injected; the socket guard fails a real connection), and drives the REAL
tick (`run_tick`) so the fault reaches the same accumulator, run-log and push decision the live run uses:

  R1  a source that refuses (429) raises ONE `prices.source:tiingo:429` fault, pages once, and does
      NOT page again on the identical next run; 401/403 and a systemic share of other failures do the
      same under their own keys; a lone 404 stays a silent coverage gap;
  R2  a basket whose priced weight is under the floor is NOT scanned — no tick, no spawn, no revert —
      even when the surviving names' Q crosses z_in (the F3 violation, with the floor-off control that
      shows the same inputs DO spawn without the gate);
  R3  `runlog.dispersion_baskets` names every basket's outcome and `sensors['dispersion']` is 'ran'
      only when all of them were scanned;
  R9  a configured sector ETF the SEC map cannot key (absent or ambiguous) pages and marks BOTH sensor
      passes degraded; a failed map load raises no such fault (it already pages as `ingest.mf_tickers`).

Membership comes through the REAL holdings path (the recorded XLK fixture). The synthetic parts — the
constituent price series and the placeholder SEC rows — are DECLARED SYNTHETIC where they are built.
The last test is the green-on-synthetic guard: it replays the pass over the REAL frozen substrate of
2026-11-14 (healthy) and 2026-11-15 (the first night of the outage) when a store is available.
"""

import copy
import json
import os
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from prospector.config import load_config
from prospector.ingest.edgar import MF_TICKERS_URL, EdgarError
from prospector.ingest.holdings import HoldingsIngest
from prospector.ingest.prices import PriceIngest, PriceIngestError
from prospector.runner import RunnerDeps, run_tick
from prospector.runner.notify import NullNotifier
from prospector.runner.runlog import RunLog
from prospector.runner.runner import _run_dispersion
from prospector.sensors import dispersion
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.store.envelope import SYSTEM_LEAD
from prospector.store.event_store import EventStore
from prospector.store.layout import StoreLayout
from prospector.store.registry import Registry
from tests.test_runner_dispersion import (CONFIG, XLK_CUSIPS, XLK_LEAD, XLK_ROW, XLK_SERIES, XLU_ROW,
                                          XLU_SERIES, _XLK_HOLDINGS, _deps, _edgar_fetch, _short_body,
                                          _tiingo_body)

SECTORS = ["XLK", "XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLU"]

# DECLARED SYNTHETIC: placeholder SEC rows for the ten sectors other than XLK (whose row carries the
# real series id the holdings fixture belongs to). They exist only so the mf map resolves the whole
# configured universe; no assertion depends on these ids being real.
_FILL_ROWS = [[9000 + i, f"S0009900{i:02d}", f"C0009900{i:02d}", t]
              for i, t in enumerate(SECTORS[1:], start=1)]
ALL_ROWS = [XLK_ROW, *_FILL_ROWS]
_SERIES = {r[3]: r[1] for r in ALL_ROWS}

_SYMBOL = re.compile(r"/daily/([^/]+)/", re.IGNORECASE)


def _symbol(url: str) -> str:
    """The `/daily/{SYMBOL}/` path segment of a Tiingo price URL."""
    m = _SYMBOL.search(url)
    assert m, f"not a tiingo daily url: {url}"
    return m.group(1).upper()


def _prices(blocks: dict, n_days=400, split_at=330, seed=11) -> dict:
    """DECLARED SYNTHETIC: `{ticker -> price Series}` for the 8 XLK-fixture constituents. Every name
    shares a common factor; a name listed in `blocks` additionally loads on its block's factor from
    `split_at` on, so the listed names fracture into the two blocks late in the window (Q departs).
    `blocks={}` is a calm single-factor basket. Same construction as test_runner_dispersion's
    `_constituent_prices`, with the block assignment a parameter so a fracture can be planted INSIDE a
    chosen subset of names (the four-name basket of R2)."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_days)
    common = rng.normal(0, 0.010, n_days)
    fac = {"A": rng.normal(0, 0.016, n_days), "B": rng.normal(0, 0.016, n_days)}
    out = {}
    for t in XLK_CUSIPS:
        r = common + rng.normal(0, 0.002, n_days)
        if t in blocks:
            blk = np.zeros(n_days)
            blk[split_at:] = fac[blocks[t]][split_at:]
            r = r + blk
        out[t] = (1 + pd.Series(r, index=dates)).cumprod() * 100.0
    return out


_ALL_FRACTURED = {"AAPL": "A", "MSFT": "A", "NVDA": "A", "ADBE": "A",
                  "AVGO": "B", "ORCL": "B", "CRM": "B", "AMD": "B"}


def _planted_z(prices: dict, tickers, cfg) -> float:
    """The departure z the sensor itself computes on a panel of exactly `tickers` (weight-desc order) —
    so a test can prove its planted fracture is a REAL crossing on the names that actually price."""
    panel = pd.DataFrame({XLK_CUSIPS[t]: prices[t] for t in tickers})
    d = cfg["dispersion"]
    q = dispersion.dispersion_q_series(dispersion.constituent_returns(panel), int(d["window_days"]),
                                       int(d["min_constituents"]))
    z = dispersion.dispersion_z(q, int(d["baseline_days"])).dropna()
    return float(z.iloc[-1]) if len(z) else float("nan")


def _cfg(sectors, *, z_in=None):
    base, base_hash = load_config(CONFIG)
    cfg = copy.deepcopy(base)
    cfg["universe"]["sectors"] = list(sectors)
    if z_in is not None:
        cfg["dispersion"]["z_in"] = z_in
        cfg["dispersion"]["z_out"] = 1.0
    return cfg, base_hash


def _fetch(bodies: dict, *, fail: dict | None = None, cap: int | None = None):
    """A Tiingo price fetch over in-memory bodies. `bodies` maps a constituent symbol to its body; any
    other symbol (the sector-grid tickers) gets a benign 1-row body. `fail` maps a symbol to the HTTP
    status its pull raises. `cap` makes the SOURCE refuse: the first `cap` requests are served, every
    request after that raises 429 — the shape of a per-hour plan cap (a fresh closure per run, since the
    cap is per run)."""
    fail = fail or {}
    served = {"n": 0}

    def fetch(url, headers):
        sym = _symbol(url)
        if cap is not None and served["n"] >= cap:
            raise PriceIngestError(f"GET {url} -> HTTP 429", status=429)
        served["n"] += 1
        if sym in fail:
            raise PriceIngestError(f"GET {url} -> HTTP {fail[sym]}", status=fail[sym])
        return bodies.get(sym, _short_body())

    return fetch


def _faults(registry) -> list:
    return [json.loads(f["payload"]) for f in registry.events_for_lead(SYSTEM_LEAD, "fault")]


def _keys(runlog) -> list:
    return [f["key"] for f in runlog.faults]


def _lead_events(registry, series_id) -> list:
    return registry.events_for_lead(dispersion_lead_id(series_id))


# === R1 + R3: a source that refuses pages ONCE, and the run log tells the truth per basket ===========

def test_rate_limited_source_raises_one_fault_pages_once_and_marks_the_pass_degraded(layout, registry):
    # Eleven baskets, each the recorded 8-name XLK membership. The source serves 24 requests and then
    # refuses with 429: the 12 sector-grid pulls, all 8 of the first basket (XLK), 4 of the second (XLC),
    # nothing after. (The 2026-11 outage was the same shape at Tiingo's free-tier 50/hour over ~27-name
    # baskets; 24 is that cap scaled to this fixture so exactly ONE basket prices whole.)
    prices = _prices(_ALL_FRACTURED)
    cfg, cfg_hash = _cfg(SECTORS)
    z = _planted_z(prices, list(XLK_CUSIPS), cfg)
    assert z >= 2.5, f"the planted fracture must be a real departure, got z={z}"
    cfg["dispersion"]["z_in"] = z * 0.9
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}
    notifier = NullNotifier()

    def tick():
        return run_tick(_deps(layout, registry, _edgar_fetch(ALL_ROWS), _fetch(bodies, cap=24),
                              lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash, notifier=notifier))

    runlog = tick()

    # R1: EXACTLY ONE source fault, on the stable key, with the counts in the message (not the key).
    source_faults = [f for f in runlog.faults if f["key"] == "prices.source:tiingo:429"]
    assert len(source_faults) == 1 and source_faults[0]["category"] == "operational"
    assert "refused 76 of 88 constituent pulls with HTTP 429" in source_faults[0]["message"]
    assert "first refusal after 24 requests this run (12 sector + 12 constituent)" in source_faults[0]["message"]
    assert not [k for k in _keys(runlog) if k and k.startswith("prices.source") and k != "prices.source:tiingo:429"]
    # ... and the tally the tolerance used to discard is in the run log.
    assert runlog.price_pulls["sector"] == {"attempted": 12, "succeeded": 12}
    assert runlog.price_pulls["constituent"] == {
        "attempted": 88, "succeeded": 12, "empty": 0, "failed": {"429": 76},
        "first_failure_at": {"429": 12}}

    # R3: the per-basket truth. One basket scanned; the half-priced one refused; the rest had no prices.
    assert runlog.dispersion_baskets["XLK"] == "scanned"
    assert runlog.dispersion_baskets["XLC"] == "below_coverage"
    assert all(runlog.dispersion_baskets[t] == "no_prices" for t in SECTORS[2:])
    assert set(runlog.dispersion_baskets) == set(SECTORS)
    assert runlog.sensors["dispersion"] == "degraded"       # NOT 'ran': one healthy basket vouches for none

    # R2: every basket under the floor raised its coverage fault and emitted NOTHING on its lead.
    for t in SECTORS[1:]:
        assert f"dispersion.coverage:{t}" in _keys(runlog)
        assert _lead_events(registry, _SERIES[t]) == []     # no tick, no spawn, no revert
    assert len(registry.events_for_lead(XLK_LEAD, "lead.spawned")) == 1   # the whole basket still works

    # The page: the shadow spawn does not page (§9e) — the FAULT does.
    assert runlog.pushed is True and len(notifier.pushes) == 1

    # The identical next run: the fault is RECORDED again (the fossil stays whole) and does NOT page.
    second = tick()
    assert _keys(second).count("prices.source:tiingo:429") == 1
    assert sorted(k for k in _keys(second) if k) == sorted(k for k in _keys(runlog) if k)
    assert len([f for f in _faults(registry) if f.get("key") == "prices.source:tiingo:429"]) == 2
    assert second.pushed is False and len(notifier.pushes) == 1


def test_unauthorised_source_raises_its_own_fault(layout, registry):
    # Every constituent pull is rejected 401 (a dead token / a plan that no longer covers the endpoint).
    cfg, cfg_hash = _cfg(["XLK", "XLU"])
    runlog = run_tick(_deps(layout, registry, _edgar_fetch([XLK_ROW, XLU_ROW]),
                            _fetch({}, fail={t: 401 for t in XLK_CUSIPS}),
                            lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash))

    assert _keys(runlog).count("prices.source:tiingo:unauthorised") == 1
    assert "prices.source:tiingo:429" not in _keys(runlog)
    assert "prices.source:tiingo:systemic" not in _keys(runlog)   # explained by the 401s — not restated
    assert runlog.dispersion_baskets == {"XLK": "no_prices", "XLU": "no_prices"}
    assert runlog.sensors["dispersion"] == "degraded" and runlog.pushed is True


def test_a_systemic_share_of_other_failures_raises_the_systemic_fault(layout, registry):
    # Three of eight names 404 in each basket (37.5% of pulls, over the 20% share): not a rate limit,
    # not an auth failure — but not "one name's coverage gap" either.
    prices = _prices({})
    cfg, cfg_hash = _cfg(["XLK", "XLU"])
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}
    runlog = run_tick(_deps(layout, registry, _edgar_fetch([XLK_ROW, XLU_ROW]),
                            _fetch(bodies, fail={"ORCL": 404, "CRM": 404, "AMD": 404}),
                            lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash))

    systemic = [f for f in runlog.faults if f["key"] == "prices.source:tiingo:systemic"]
    assert len(systemic) == 1 and "6 of 16 constituent pulls" in systemic[0]["message"]
    assert "prices.source:tiingo:429" not in _keys(runlog)
    assert runlog.price_pulls["constituent"]["failed"] == {"404": 6}
    assert runlog.pushed is True


def test_a_lone_constituent_404_stays_a_silent_coverage_gap(layout, registry):
    # The design intent the tolerance was built for, protected: ONE low-weight name 404s in an
    # otherwise healthy basket. No fault, the basket is scanned, and its tick is emitted.
    prices = _prices(_ALL_FRACTURED)
    priced = [t for t in XLK_CUSIPS if t != "AMD"]
    cfg, cfg_hash = _cfg(["XLK", "XLU"])
    z = _planted_z(prices, priced, cfg)
    assert z >= 2.5, f"the seven-name panel must genuinely depart, got z={z}"
    cfg["dispersion"]["z_in"] = z * 0.9
    notifier = NullNotifier()

    runlog = run_tick(_deps(layout, registry, _edgar_fetch([XLK_ROW, XLU_ROW]),
                            _fetch({t: _tiingo_body(s) for t, s in prices.items()}, fail={"AMD": 404}),
                            lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash, notifier=notifier))

    assert runlog.faults == []                                           # no fault of ANY kind
    assert runlog.dispersion_baskets == {"XLK": "scanned", "XLU": "scanned"}
    assert runlog.sensors["dispersion"] == "ran"
    assert runlog.price_pulls["constituent"]["failed"] == {"404": 2}     # counted, not faulted
    tick = json.loads(registry.events_for_lead(XLK_LEAD, "dispersion.tick")[0]["payload"])
    assert tick["n_constituents"] == 7                                   # scanned on what priced
    assert runlog.pushed is False and notifier.pushes == []


def test_a_basket_with_no_valid_z_is_recorded_as_such_not_as_scanned(layout, registry):
    # 1-row bodies: every name prices, coverage is whole, but nothing is warmed — `scan` returns quietly.
    # That is honest and healthy ('ran'), but it is NOT a scan, and the run log says which it was.
    cfg, cfg_hash = _cfg(["XLK", "XLU"])
    runlog = run_tick(_deps(layout, registry, _edgar_fetch([XLK_ROW, XLU_ROW]), _fetch({}),
                            lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash))

    assert runlog.dispersion_baskets == {"XLK": "no_valid_z", "XLU": "no_valid_z"}
    assert runlog.sensors["dispersion"] == "ran" and runlog.faults == []


# === R2: the F3 violation — a basket scored on a degenerate universe =================================

def test_a_four_name_basket_that_crosses_z_in_is_refused_not_spawned(layout, registry, tmp_path):
    # The top four constituents price; the other four fail. The fracture is planted INSIDE the four
    # survivors, so the four-name Q genuinely crosses z_in — `min_constituents` (4) passes it. Only the
    # weight floor stands between this and a shadow lead spawned on a universe nobody chose.
    survivors = ["AAPL", "MSFT", "NVDA", "ADBE"]
    prices = _prices({"AAPL": "A", "MSFT": "A", "NVDA": "B", "ADBE": "B"})
    cfg, cfg_hash = _cfg(["XLK", "XLU"])
    z = _planted_z(prices, survivors, cfg)
    assert z >= 2.5, f"the four-name panel must genuinely cross the real z_in, got z={z}"
    cfg["dispersion"]["z_in"] = z * 0.9
    bodies = {t: _tiingo_body(prices[t]) for t in survivors}
    fail = {t: 404 for t in XLK_CUSIPS if t not in survivors}

    runlog = run_tick(_deps(layout, registry, _edgar_fetch([XLK_ROW, XLU_ROW]), _fetch(bodies, fail=fail),
                            lambda u, h: _XLK_HOLDINGS, cfg=cfg, cfg_hash=cfg_hash))

    assert runlog.dispersion_baskets == {"XLK": "below_coverage", "XLU": "below_coverage"}
    assert _lead_events(registry, XLK_SERIES) == [] and _lead_events(registry, XLU_SERIES) == []
    cov = [f for f in _faults(registry) if f.get("key") == "dispersion.coverage:XLK"]
    assert len(cov) == 1 and cov[0]["category"] == "operational"
    assert cov[0]["coverage_achieved"] == pytest.approx(0.766304, abs=1e-6)   # 0.705 of 0.92 priceable
    assert cov[0]["coverage_required"] == 0.90
    assert "4 of 8 priceable constituents priced" in cov[0]["message"]

    # THE CONTROL — the same inputs with the floor switched off DO spawn. This is the pre-fix behaviour,
    # reproduced, so the assertion above is the floor biting and not the fixture failing to cross.
    off = copy.deepcopy(cfg)
    off["dispersion"]["min_priced_coverage"] = 0.0
    layout2 = StoreLayout(tmp_path / "floor_off")
    registry2 = Registry(layout2.registry_path())
    try:
        run_tick(_deps(layout2, registry2, _edgar_fetch([XLK_ROW, XLU_ROW]), _fetch(bodies, fail=fail),
                       lambda u, h: _XLK_HOLDINGS, cfg=off, cfg_hash=cfg_hash))
        assert len(registry2.events_for_lead(XLK_LEAD, "lead.spawned")) == 1
    finally:
        registry2.close()


# === R9: a sector ETF the SEC map cannot key ========================================================

def _r9_tick(layout, registry, rows, notifier):
    cfg, cfg_hash = _cfg(["XLK", "XLU", "XLE"])
    return run_tick(_deps(layout, registry, _edgar_fetch(rows), _fetch({}), lambda u, h: _XLK_HOLDINGS,
                          cfg=cfg, cfg_hash=cfg_hash, notifier=notifier))


@pytest.mark.parametrize("rows,reason", [
    ([XLK_ROW, XLU_ROW], "absent"),                                                  # XLE has no row
    ([XLK_ROW, XLU_ROW, [1003, "S000000071", "C000000071", "XLE"],
      [1004, "S000000072", "C000000072", "XLE"]], "ambiguous"),                      # XLE -> two series
])
def test_an_unresolved_sector_etf_pages_once_and_degrades_both_sensors(layout, registry, rows, reason):
    notifier = NullNotifier()
    runlog = _r9_tick(layout, registry, rows, notifier)

    unresolved = [f for f in runlog.faults if f["key"] == "universe.unresolved:XLE"]
    assert len(unresolved) == 1 and unresolved[0]["category"] == "operational"
    assert f"XLE: configured sector ETF is {reason}" in unresolved[0]["message"]
    assert [f for f in _faults(registry) if f.get("key") == "universe.unresolved:XLE"][0]["reason"] == reason
    assert runlog.dispersion_baskets["XLE"] == "unresolved"
    # BOTH passes ran on a reduced universe and say so — xcorr lost XLK×XLE and XLU×XLE.
    assert runlog.sensors["xcorr"] == "degraded" and runlog.sensors["dispersion"] == "degraded"
    assert runlog.pushed is True and len(notifier.pushes) == 1

    # The identical next run records the fault again and does not page again.
    second = _r9_tick(layout, registry, rows, notifier)
    assert _keys(second).count("universe.unresolved:XLE") == 1
    assert second.pushed is False and len(notifier.pushes) == 1


def test_a_failed_map_load_raises_no_unresolved_fault(layout, registry):
    # The SEC map itself fails to load. That already pages as `ingest.mf_tickers`; one `unresolved`
    # fault per configured sector beside it would be a storm restating a single cause.
    def edgar_fetch(url, headers):
        if url == MF_TICKERS_URL:
            raise EdgarError(f"GET {url} -> HTTP 503", status=503)
        raise EdgarError(f"no fixture for {url}", status=404)

    cfg, cfg_hash = _cfg(["XLK", "XLU", "XLE"])
    runlog = run_tick(_deps(layout, registry, edgar_fetch, _fetch({}), lambda u, h: _XLK_HOLDINGS,
                            cfg=cfg, cfg_hash=cfg_hash))

    assert any(f["subsystem"] == "ingest.mf_tickers" for f in runlog.faults)
    assert not [f for f in runlog.faults if f["subsystem"] == "universe.unresolved"]
    assert runlog.dispersion_baskets == {}
    assert runlog.sensors["dispersion"] == "skipped"        # the pass did not run — its old meaning


# === the green-on-synthetic guard: the REAL frozen substrate of the outage ===========================

_REAL_STORE = os.environ.get("PROSPECTOR_REAL_STORE")


def _replay_real_dispersion_pass(real: Path, date: str, tmp_path: Path):
    """Drive `_run_dispersion` over the REAL frozen inputs of `date`: that night's SEC map, each
    basket's frozen holdings file, and the frozen Tiingo price files. A symbol with NO frozen price
    file that night is a pull the source refused, replayed as a 429 (the status is the spec's one
    inference — the pre-fix code discarded the exception, so no status was ever recorded). Nothing is
    written to the real store: the pass runs against a scratch store under `tmp_path`."""
    mf = json.loads((real / "ingest" / "edgar" / date / "company_tickers_mf.json").read_bytes())
    holdings = {f.stem.lower(): f.read_bytes()
                for f in (real / "ingest" / "holdings").glob(f"*/{date}/*.xlsx")}
    price_dir = real / "ingest" / "prices" / "tiingo" / date

    def holdings_fetch(url, headers):
        for ticker, body in holdings.items():
            if f"-{ticker}." in url.lower():
                return body
        raise AssertionError(f"no frozen holdings for {url}")

    def price_fetch(url, headers):
        f = price_dir / f"{_symbol(url)}.json"
        if not f.is_file():
            raise PriceIngestError(f"GET {url} -> HTTP 429", status=429)
        return f.read_bytes()

    cfg, cfg_hash = load_config(CONFIG)
    layout = StoreLayout(tmp_path / f"scratch_{date}")
    registry = Registry(layout.registry_path())
    now = f"{date}T23:30:00Z"
    try:
        deps = RunnerDeps(
            layout=layout, registry=registry, event_store=EventStore(layout, registry),
            edgar_client=None,
            price_ingest=PriceIngest(layout, fetch=price_fetch, clock=lambda: date,
                                     sleep=lambda _s: None, api_token="tiingo-test-token"),
            holdings_ingest=HoldingsIngest(layout, fetch=holdings_fetch, clock=lambda: date),
            notifier=NullNotifier(), cfg=cfg, cfg_hash=cfg_hash, now=now, run_id=f"replay_{date}",
            monotonic=lambda: 0.0)
        runlog, faults = RunLog(run_id=deps.run_id, ts=now, date=date), []
        _run_dispersion(deps, deps.event_store, now, faults, runlog, mf)
        return runlog, faults
    finally:
        registry.close()


@pytest.mark.slow
@pytest.mark.skipif(not _REAL_STORE, reason="set PROSPECTOR_REAL_STORE to a store holding the "
                                            "2026-11-14 / 2026-11-15 frozen ingest to run this")
def test_real_substrate_the_last_healthy_night_ran_and_the_first_outage_night_is_degraded(tmp_path):
    real = Path(_REAL_STORE)
    for date in ("2026-11-14", "2026-11-15"):
        if not (real / "ingest" / "prices" / "tiingo" / date).is_dir():
            pytest.skip(f"{real} holds no frozen prices for {date}")

    # 2026-11-14 — 317 price files (12 sector + 305 constituent): every pull lands, no fault, 'ran'.
    healthy, healthy_faults = _replay_real_dispersion_pass(real, "2026-11-14", tmp_path)
    assert healthy.sensors["dispersion"] == "ran"
    assert healthy_faults == []
    assert healthy.price_pulls["constituent"] == {
        "attempted": 305, "succeeded": 305, "empty": 0, "failed": {}, "first_failure_at": {}}
    # Ten baskets are scanned. XLC is `no_valid_z` — and that is REAL, not a fixture artifact: its
    # bipartition is degenerate (Q = NaN) on dozens of days in every trailing year, and the Q baseline
    # needs 252 unbroken days, so XLC has never produced a z on any night since 2026-07-10. R3 is what
    # made that visible; it is recorded as an open finding for Design (docs/bugs/INDEX.md,
    # DISPERSION-XLC-NEVER-VALID-Z), not fixed here — the fix is sensor math, a §4b calibration call.
    assert healthy.dispersion_baskets == {**{t: "scanned" for t in SECTORS}, "XLC": "no_valid_z"}

    # 2026-11-15 — 50 price files (12 sector + 38 constituent): the pass the old code called 'ran'.
    outage, outage_faults = _replay_real_dispersion_pass(real, "2026-11-15", tmp_path)
    assert outage.sensors["dispersion"] == "degraded"
    assert [f["key"] for f in outage_faults].count("prices.source:tiingo:429") == 1
    assert outage.dispersion_baskets["XLK"] == "scanned"            # the one basket that priced whole
    assert outage.dispersion_baskets["XLC"] == "below_coverage"     # the four-name basket: refused
    assert all(outage.dispersion_baskets[t] == "no_prices" for t in SECTORS[2:])
    assert outage.price_pulls["constituent"]["succeeded"] == 38
