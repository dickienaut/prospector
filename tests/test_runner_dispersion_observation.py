"""Source-health R8 — every scanned basket leaves one compact `dispersion.observation` per price date
(docs/decisions/2026-12-11-dispersion-observation-every-scanned-basket.md).

Before this a basket that was not an active lead left NO dispersion record: nine of eleven baskets had
no daily history, so a gap could only be reconstructed by replaying prices that keep being re-adjusted.
Tests are OFFLINE (the socket guard fails any real connection).

What is pinned here:
  - a QUIET basket writes one observation, on `_system`, with the compact payload and nothing else —
    no lead, no spawn, no page;
  - an ACTIVE basket writes one too, and its q / z / baseline / matrix size are THE SAME NUMBERS the
    generous `dispersion.tick` carries (one reading, two records, no disagreement);
  - the guard: a same-day re-run writes no second observation for the same `(series_id, as_of)`, while
    a run whose price date has moved writes a new one;
  - a basket the coverage floor refused, or one with no valid z, writes none;
  - it is a record and not a signal: recognised by the fold (never an unknown type), absent from the
    dispersion trigger vocabulary, and invisible to the lead's own fold;
  - a failed write is a soft fault and never changes the basket's outcome.

Membership comes through the REAL holdings path (the recorded XLK fixture); the constituent prices are
DECLARED SYNTHETIC (built by `tests.test_runner_dispersion._constituent_prices`).
"""

import copy
import json
from pathlib import Path

import pytest

from prospector.config import load_config
from prospector.fold.fold import V1_TYPES, fold
from prospector.ingest.holdings import HoldingsIngest
from prospector.ingest.prices import PriceIngest, PriceIngestError
from prospector.runner import RunnerDeps, run_tick
from prospector.runner.notify import NullNotifier
from prospector.runner.runner import (_DISPERSION_TRIGGER_TYPES, _dispersion_observation_keys,
                                      _record_dispersion_observation)
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.store.envelope import SYSTEM_LEAD
from prospector.store.event_store import EventStore
from prospector.store.layout import StoreLayout
from prospector.store.registry import Registry
from tests.test_runner_source_health import _REAL_STORE, _replay_real_dispersion_pass
from tests.test_runner_dispersion import (CONFIG, XLK_CUSIPS, XLK_LEAD, XLK_SERIES, XLU_SERIES, _BOTH_ROWS,
                                          _XLK_HOLDINGS, _constituent_prices, _edgar, _edgar_fetch,
                                          _one_basket_cfg, _price_fetch, _short_body, _tiingo_body)

NOW = "2026-07-14T22:30:00Z"
NEXT_NIGHT = "2026-07-15T22:30:00Z"
XLU_LEAD = dispersion_lead_id(XLU_SERIES)


def _deps(layout, registry, price_fetch, cfg, cfg_hash, *, now=NOW, run_id="run_obs", notifier=None):
    return RunnerDeps(
        layout=layout, registry=registry, event_store=EventStore(layout, registry),
        edgar_client=_edgar(layout, _edgar_fetch(_BOTH_ROWS)),
        price_ingest=PriceIngest(layout, fetch=price_fetch, clock=lambda: now[:10],
                                 sleep=lambda _s: None, api_token="tiingo-test-token"),
        holdings_ingest=HoldingsIngest(layout, fetch=lambda u, h: _XLK_HOLDINGS, clock=lambda: now[:10]),
        notifier=notifier if notifier is not None else NullNotifier(),
        cfg=cfg, cfg_hash=cfg_hash, now=now, run_id=run_id, monotonic=lambda: 0.0)


def _calm_cfg():
    base, base_hash = load_config(CONFIG)
    cfg = copy.deepcopy(base)
    cfg["universe"]["sectors"] = ["XLK", "XLU"]   # the universe the served SEC map resolves in full
    return cfg, base_hash


def _observations(registry):
    return [json.loads(r["payload"]) for r in registry.events_for_lead(SYSTEM_LEAD, "dispersion.observation")]


_FIELDS = {"series_id", "ticker", "as_of", "q", "q_baseline_mean", "q_baseline_std", "z",
           "n_constituents", "coverage_actual", "state"}


# === a QUIET basket leaves a record ==================================================================

def test_a_quiet_basket_writes_one_compact_observation_and_nothing_else(layout, registry):
    prices = _constituent_prices(fractured=False)
    cfg, cfg_hash = _calm_cfg()
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}
    notifier = NullNotifier()

    runlog = run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash, notifier=notifier))

    assert runlog.dispersion_baskets == {"XLK": "scanned", "XLU": "scanned"}
    obs = _observations(registry)
    assert sorted(o["series_id"] for o in obs) == sorted([XLK_SERIES, XLU_SERIES])   # one per basket
    xlk = next(o for o in obs if o["series_id"] == XLK_SERIES)
    assert set(xlk) == _FIELDS                                  # compact: no membership, clusters, matrix
    assert xlk["ticker"] == "XLK" and xlk["state"] == "quiet"
    assert xlk["as_of"] == prices["AAPL"].index[-1].date().isoformat()   # the PRICE date, not the run date
    assert xlk["n_constituents"] == len(XLK_CUSIPS)
    assert xlk["q"] is not None and xlk["z"] is not None and abs(xlk["z"]) < cfg["dispersion"]["z_in"]
    assert xlk["q_baseline_mean"] is not None and xlk["q_baseline_std"] is not None
    assert 0.0 < xlk["coverage_actual"] <= 1.0
    # A record, not a signal: no lead exists, nothing spawned, nothing paged.
    assert registry.events_for_lead(XLK_LEAD) == [] and registry.events_for_lead(XLU_LEAD) == []
    assert runlog.changed_leads == {} and runlog.pushed is False and notifier.pushes == []
    assert runlog.event_counts.get("dispersion.observation") == 2


# === an ACTIVE basket: the observation and the tick are one reading ===================================

def test_an_active_baskets_observation_matches_its_generous_tick(layout, registry):
    prices = _constituent_prices(fractured=True)
    cfg, cfg_hash, _z = _one_basket_cfg(prices)
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}

    runlog = run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash))

    tick = json.loads(registry.events_for_lead(XLK_LEAD, "dispersion.tick")[0]["payload"])
    obs = next(o for o in _observations(registry) if o["series_id"] == XLK_SERIES)
    assert obs["state"] == "active"
    assert (obs["q"], obs["z"], obs["as_of"]) == (tick["q"], tick["z"], tick["as_of"])
    assert obs["q_baseline_mean"] == tick["q_baseline"]["mean"]
    assert obs["q_baseline_std"] == tick["q_baseline"]["std"]
    # The matrix size the Q was computed on — the tick's own number, NOT the priceable-member count.
    assert obs["n_constituents"] == tick["n_constituents"] == len(tick["split_membership"])
    # The shadow spawn still does not page (§4b), and the observation adds no page-worthy delta.
    assert runlog.pushed is False
    # The lead's own stream carries the spawn + tick only: the observation is on `_system`.
    # (Sorted: the two share one `ts`, so their order in the stream is by event id.)
    assert sorted(r["type"] for r in registry.events_for_lead(XLK_LEAD)) == ["dispersion.tick", "lead.spawned"]


def test_a_dropped_constituent_shrinks_n_constituents_to_the_matrix_size(layout, registry):
    # AMD 404s: 7 of 8 names price (over the 0.90 floor). The matrix is 7 wide while the priceable
    # membership is still 8 — the observation must carry 7, the number the Q was computed on.
    prices = _constituent_prices(fractured=False)
    cfg, cfg_hash = _calm_cfg()
    bodies = {t: _tiingo_body(s) for t, s in prices.items() if t != "AMD"}
    inner = _price_fetch(bodies)

    def fetch(url, headers):
        if "/DAILY/AMD/" in url.upper():
            raise PriceIngestError("no such symbol", status=404)
        return inner(url, headers)

    run_tick(_deps(layout, registry, fetch, cfg, cfg_hash))
    obs = next(o for o in _observations(registry) if o["series_id"] == XLK_SERIES)
    assert obs["n_constituents"] == len(XLK_CUSIPS) - 1


# === the guard: one observation per (series_id, as_of) ================================================

def test_a_same_day_rerun_writes_no_second_observation(layout, registry):
    prices = _constituent_prices(fractured=False)
    cfg, cfg_hash = _calm_cfg()
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}

    run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash))
    first = _observations(registry)
    runlog2 = run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash, run_id="run_obs_again"))

    assert _observations(registry) == first and len(first) == 2          # nothing added
    assert "dispersion.observation" not in runlog2.event_counts
    assert runlog2.dispersion_baskets == {"XLK": "scanned", "XLU": "scanned"}   # ...and it DID scan


def test_a_weekend_run_writes_none_but_a_new_price_date_does(layout, registry):
    cfg, cfg_hash = _calm_cfg()
    friday = _constituent_prices(fractured=False, n_days=400)
    bodies = {t: _tiingo_body(s) for t, s in friday.items()}
    run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash))

    # The next night the source returns the SAME last price date (a weekend): no new reading to record.
    run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash, now=NEXT_NIGHT, run_id="run_sat"))
    assert len(_observations(registry)) == 2

    # A night whose prices end one business day later: `as_of` moved, so each basket records again.
    monday = _constituent_prices(fractured=False, n_days=401)
    later = {t: _tiingo_body(s) for t, s in monday.items()}
    run_tick(_deps(layout, registry, _price_fetch(later), cfg, cfg_hash, now="2026-07-16T22:30:00Z",
                   run_id="run_mon"))
    obs = _observations(registry)
    assert len(obs) == 4
    assert sorted({o["as_of"] for o in obs}) == [friday["AAPL"].index[-1].date().isoformat(),
                                                 monday["AAPL"].index[-1].date().isoformat()]
    assert _dispersion_observation_keys(_deps(layout, registry, _price_fetch(later), cfg, cfg_hash)) == {
        (o["series_id"], o["as_of"]) for o in obs}


# === a basket that was not scanned writes none ========================================================

def test_no_valid_z_and_below_coverage_write_no_observation(layout, registry):
    cfg, cfg_hash = _calm_cfg()
    # (a) every constituent returns one row: the basket reaches `scan` but no z is valid.
    run_tick(_deps(layout, registry, lambda url, headers: _short_body(), cfg, cfg_hash))
    assert _observations(registry) == []

    # (b) the source refuses every constituent: the coverage floor refuses the basket before `scan`.
    def refused(url, headers):
        up = url.upper()
        if any(f"/DAILY/{t}/" in up for t in XLK_CUSIPS):
            raise PriceIngestError("rate limited", status=429)
        return _short_body()

    runlog = run_tick(_deps(layout, registry, refused, cfg, cfg_hash, now=NEXT_NIGHT, run_id="run_refused"))
    assert set(runlog.dispersion_baskets.values()) == {"no_prices"}
    assert _observations(registry) == []


# === a record, not a signal ===========================================================================

def test_the_observation_is_recognised_but_is_no_trigger_and_no_lead_state(layout, registry):
    prices = _constituent_prices(fractured=True)
    cfg, cfg_hash, _z = _one_basket_cfg(prices)
    bodies = {t: _tiingo_body(s) for t, s in prices.items()}
    run_tick(_deps(layout, registry, _price_fetch(bodies), cfg, cfg_hash))

    assert "dispersion.observation" in V1_TYPES
    assert "dispersion.observation" not in _DISPERSION_TRIGGER_TYPES
    # Folding `_system` (where it lives) counts it as a known type, never an unknown one.
    system = fold(registry.events_for_lead(SYSTEM_LEAD))
    assert all(u["type"] != "dispersion.observation" for u in system["unknown_types"]["items"])
    # The lead's fold is exactly what its spawn + tick make it; the observation is not in its stream.
    state = fold(registry.events_for_lead(XLK_LEAD))
    assert state["status"] == "active" and state["event_count"] == 2


def test_a_failed_observation_write_is_a_soft_fault_and_keeps_the_basket_scanned(layout, registry):
    class _Refusing:
        def __init__(self, inner):
            self.inner, self.refused = inner, 0

        def append(self, raw):
            if raw["type"] == "dispersion.observation":
                self.refused += 1
                raise OSError("disk full")
            return self.inner.append(raw)

    store, faults, observed = _Refusing(EventStore(layout, registry)), [], set()
    result = {"as_of": "2026-07-13", "z": 0.4, "q": 0.1, "n_matrix": 8, "state": "quiet",
              "q_baseline": {"mean": 0.09, "std": 0.02, "window": 252}}
    _record_dispersion_observation(store, NOW, faults, XLK_SERIES, "XLK", result, 0.91, observed)  # must not raise

    assert store.refused == 1 and observed == set()             # not marked as recorded: the next run retries
    assert [f["key"] for f in faults] == ["dispersion.observation:XLK"]
    assert faults[0]["category"] == "operational"


# === the REAL frozen substrate: the last healthy night and the first outage night =====================

@pytest.mark.slow
@pytest.mark.skipif(not _REAL_STORE, reason="set PROSPECTOR_REAL_STORE to a store holding the "
                                            "2026-11-14 / 2026-11-15 frozen ingest to run this")
def test_real_substrate_one_observation_per_scanned_basket(tmp_path):
    real = Path(_REAL_STORE)
    for date in ("2026-11-14", "2026-11-15"):
        if not (real / "ingest" / "prices" / "tiingo" / date).is_dir():
            pytest.skip(f"{real} holds no frozen prices for {date}")

    def observations(date):
        runlog, _faults = _replay_real_dispersion_pass(real, date, tmp_path)
        registry = Registry(StoreLayout(tmp_path / f"scratch_{date}").registry_path())
        try:
            return runlog, _observations(registry)
        finally:
            registry.close()

    # The last healthy night: ten baskets scanned, XLC has no valid z -> ten observations, none for XLC.
    healthy, obs = observations("2026-11-14")
    scanned = sorted(t for t, v in healthy.dispersion_baskets.items() if v == "scanned")
    assert len(scanned) == 10 and healthy.dispersion_baskets["XLC"] == "no_valid_z"
    assert sorted(o["ticker"] for o in obs) == scanned
    assert len({o["series_id"] for o in obs}) == 10
    assert all(set(o) == _FIELDS for o in obs)
    assert len({o["as_of"] for o in obs}) == 1 and obs[0]["as_of"] <= "2026-11-14"
    assert all(o["n_constituents"] >= 10 and o["q"] is not None and o["z"] is not None for o in obs)

    # The first outage night: only XLK priced whole, so only XLK is on record. The other ten baskets'
    # absence is explained by the run-log's per-basket map (R3), not by silence.
    outage, obs = observations("2026-11-15")
    assert [o["ticker"] for o in obs] == ["XLK"]
    assert sorted(t for t, v in outage.dispersion_baskets.items() if v == "scanned") == ["XLK"]
