"""Source-health R4 — a stale ACTIVE lead faults (docs/decisions/2026-12-11-stale-active-lead-fault.md).

Both sensors tick an active lead on every run. One that stops ticking is a sensor that stopped reaching
it, and before this check nothing said so: the 2026-11 blackout left two dispersion leads `active` on a z
from 2026-11-14 for four weeks. Tests are OFFLINE (the socket guard fails any real connection).

What is pinned here:
  - the boundary is counted in UTC CALENDAR days and is strict: three days old is not stale, four is,
    and a run that starts a second earlier than the last tick does not shift it;
  - a four-day-stale SHADOW lead raises `lead.stale:{lead}` (operational) and pages, a persisting one
    does not page again the next night, and the fold of that lead is byte-identical before and after;
  - only ACTIVE leads are checked (a reverted lead is never stale);
  - THE EXEMPTION: on a run the stress gate froze, an active xcorr pair emits nothing BY CONTRACT (§4a),
    so xcorr leads are skipped — and a run where xcorr was merely SKIPPED (no prices) is NOT exempt.

Every lead and price body here is DECLARED SYNTHETIC (built in this file); the holdings body is the
recorded XLK fixture. House convention: each test builds its own RunnerDeps.
"""

import copy
import json
from pathlib import Path

import numpy as np
import pandas as pd

from prospector.config import load_config
from prospector.dashboard import views
from prospector.fold.fold import fold
from prospector.identity.resolution import ResolutionMachine
from prospector.ingest.edgar import MF_TICKERS_URL, EdgarClient, EdgarError
from prospector.ingest.holdings import HoldingsIngest
from prospector.ingest.prices import PriceIngest, PriceIngestError
from prospector.primitives.atomic import canonical_json, write_atomic
from prospector.runner import RunnerDeps, run_tick
from prospector.runner.notify import NullNotifier
from prospector.runner.runlog import RunLog
from prospector.runner.runner import _check_stale_leads, _compute_push
from prospector.sensors import xcorr
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.sensors.xcorr import xcorr_lead_id
from prospector.store.envelope import SYSTEM_LEAD
from prospector.store.event_store import EventStore

CONFIG = Path("config") / "prospector.yaml"
NOW = "2026-07-14T23:30:05Z"
NEXT_NIGHT = "2026-07-15T23:30:04Z"

XLK_ROW = [1001, "S000000001", "C000000001", "XLK"]
XLU_ROW = [1002, "S000000002", "C000000002", "XLU"]
XLKxXLU = xcorr_lead_id(["S000000001", "S000000002"])
# A dispersion lead on a series OUTSIDE the configured universe: no sensor pass in these ticks can reach
# it, which is exactly the condition under test (declared synthetic).
ORPHAN_SERIES = "S000099999"
ORPHAN_LEAD = dispersion_lead_id(ORPHAN_SERIES)

_XLK_HOLDINGS = (Path(__file__).parent / "fixtures" / "holdings" / "XLK_2026-07-02.csv").read_bytes()


def _cfg():
    cfg, cfg_hash = load_config(CONFIG)
    cfg = copy.deepcopy(cfg)
    cfg["universe"]["sectors"] = ["XLK", "XLU"]   # the universe this file's SEC map resolves in full
    cfg["universe"]["market"] = "SPY"
    return cfg, cfg_hash


def _edgar_fetch():
    body = json.dumps({"fields": ["cik", "seriesId", "classId", "symbol"],
                       "data": [XLK_ROW, XLU_ROW]}).encode()

    def fetch(url, headers):
        if url == MF_TICKERS_URL:
            return body
        raise EdgarError(f"no fixture for {url}", status=404)
    return fetch


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _deps(layout, registry, price_fetch, *, now=NOW, run_id="run_stale", notifier=None):
    cfg, cfg_hash = _cfg()
    c = _Clock()
    edgar = EdgarClient("Test/1.0 (test@example.com)", fetch=_edgar_fetch(), clock=c,
                        sleep=lambda s: setattr(c, "t", c.t + s),
                        persist=lambda name, body: write_atomic(layout.edgar_path(now[:10], name), body))
    return RunnerDeps(
        layout=layout, registry=registry, event_store=EventStore(layout, registry), edgar_client=edgar,
        price_ingest=PriceIngest(layout, fetch=price_fetch, clock=lambda: now[:10],
                                 sleep=lambda _s: None, api_token="tiingo-test-token"),
        holdings_ingest=HoldingsIngest(layout, fetch=lambda u, h: _XLK_HOLDINGS, clock=lambda: now[:10]),
        notifier=notifier if notifier is not None else NullNotifier(),
        cfg=cfg, cfg_hash=cfg_hash, now=now, run_id=run_id, monotonic=lambda: 0.0)


def _one_row_prices(url, headers):
    """One valid Tiingo row per symbol: an unwarmed panel, so xcorr runs and emits nothing."""
    return json.dumps([{"date": "2024-01-01T00:00:00.000Z", "close": 200.0, "adjClose": 100.0,
                        "splitFactor": 1.0}]).encode()


def _no_prices(url, headers):
    raise PriceIngestError(f"no body for {url}", status=404)


def _crisis_bodies(n=420, seed=7) -> dict:
    """{ticker -> Tiingo body}: both sectors are the market plus a sliver of noise, so their raw pairwise
    correlation sits near 1 on every day — far over the 0.85 crisis level. Declared synthetic."""
    rng = np.random.default_rng(seed)
    mkt = rng.normal(0, 0.01, n)
    series = {"SPY": mkt,
              "XLK": 1.1 * mkt + rng.normal(0, 0.0003, n),
              "XLU": 0.9 * mkt + rng.normal(0, 0.0003, n)}
    dates = [d.strftime("%Y-%m-%dT00:00:00.000Z") for d in pd.date_range("2025-01-01", periods=n, freq="D")]
    out = {}
    for k, r in series.items():
        prices = (1 + pd.Series(r)).cumprod() * 100.0
        out[k] = json.dumps([{"date": d, "close": float(p), "adjClose": float(p), "splitFactor": 1.0}
                             for d, p in zip(dates, prices)]).encode()
    return out


def _crisis_prices(url, headers):
    for t, body in _crisis_bodies().items():
        if t in url.upper():
            return body
    raise PriceIngestError(f"no body for {url}", status=404)


def _seed_dispersion(store, lead, *, spawned, last_tick, shadow=True):
    store.append({"ts": spawned, "lead": lead, "type": "lead.spawned",
                  "payload": {"spawner": "dispersion", "display": "XLZ dispersion", "series_id": ORPHAN_SERIES,
                              "ticker": "XLZ", "shadow": shadow, "spawned_at": spawned}, "schema": 1})
    store.append({"ts": last_tick, "lead": lead, "type": "dispersion.tick",
                  "payload": {"display": "XLZ dispersion", "z": 3.4, "as_of": last_tick[:10]}, "schema": 1})


def _seed_xcorr(store, lead, *, spawned, last_tick=None):
    store.append({"ts": spawned, "lead": lead, "type": "lead.spawned",
                  "payload": {"spawner": "xcorr", "display": "XLK×XLU", "display_pair": ["XLK", "XLU"],
                              "shadow": False}, "schema": 1})
    store.append({"ts": spawned, "lead": lead, "type": "xcorr.departure",
                  "payload": {"display": "XLK×XLU", "z": 3.1, "market_stress": False}, "schema": 1})
    if last_tick:
        store.append({"ts": last_tick, "lead": lead, "type": "xcorr.tick",
                      "payload": {"display": "XLK×XLU", "z": 2.9, "market_stress": False}, "schema": 1})


def _stale_faults(registry):
    return [p for p in (json.loads(f["payload"]) for f in registry.events_for_lead(SYSTEM_LEAD, "fault"))
            if p["subsystem"] == "lead.stale"]


# === the boundary: UTC calendar days, strict =========================================================

def test_three_days_old_is_not_stale_and_four_is(layout, registry):
    store = EventStore(layout, registry)
    # Three nights back, and the tick landed one second LATER in the day than tonight's run starts: by
    # elapsed time that is 2 days 23:59:59, by calendar it is 3. Either way it is inside a 3-day limit.
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:06Z", last_tick="2026-07-11T23:30:06Z")
    assert views.stale_active_leads(registry, NOW, 3) == []

    # The SAME lead read one night later is four calendar days old, even though the run started a second
    # EARLIER in the day than the tick (3 days 23:59:58 elapsed). Counting elapsed 24h periods would call
    # this 3 and miss it — the jitter that made the weekly heartbeat fire every 8 days.
    stale = views.stale_active_leads(registry, NEXT_NIGHT, 3)
    assert [(s["lead"], s["age_days"], s["shadow"], s["last_tick"]) for s in stale] == [
        (ORPHAN_LEAD, 4, True, "2026-07-11T23:30:06Z")]


def test_a_reverted_lead_is_never_stale(layout, registry):
    store = EventStore(layout, registry)
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-06-01T23:30:00Z", last_tick="2026-06-10T23:30:00Z")
    store.append({"ts": "2026-06-11T23:30:00Z", "lead": ORPHAN_LEAD, "type": "dispersion.reverted",
                  "payload": {"display": "XLZ dispersion", "z": 0.4}, "schema": 1})
    assert fold(registry.events_for_lead(ORPHAN_LEAD))["status"] == "reverted"
    assert views.stale_active_leads(registry, NOW, 3) == []   # a month old, and correctly silent


def test_a_lead_with_no_tick_is_aged_from_its_spawn(layout, registry):
    store = EventStore(layout, registry)
    store.append({"ts": "2026-07-09T23:30:00Z", "lead": ORPHAN_LEAD, "type": "lead.spawned",
                  "payload": {"spawner": "dispersion", "display": "XLZ dispersion", "shadow": True,
                              "spawned_at": "2026-07-09T23:30:00Z"}, "schema": 1})
    stale = views.stale_active_leads(registry, NOW, 3)
    assert [(s["lead"], s["age_days"], s["last_tick"]) for s in stale] == [
        (ORPHAN_LEAD, 5, "2026-07-09T23:30:00Z")]


def test_last_tick_ignores_accretions_and_verdicts(layout, registry):
    # A corroboration landing on a lead says nothing about whether its sensor still reaches it.
    store = EventStore(layout, registry)
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-08T23:30:00Z")
    store.append({"ts": "2026-07-13T23:30:00Z", "lead": ORPHAN_LEAD, "type": "rebalance",
                  "payload": {"series_id": ORPHAN_SERIES, "added": [], "removed": []}, "schema": 1})
    assert views.last_tick_ts(registry.events_for_lead(ORPHAN_LEAD)) == "2026-07-08T23:30:00Z"
    assert views.last_tick_by_lead(registry) == {ORPHAN_LEAD: "2026-07-08T23:30:00Z"}
    assert [s["age_days"] for s in views.stale_active_leads(registry, NOW, 3)] == [6]


# === the spec's acceptance test: a four-day-stale SHADOW lead faults and pages, the fold is untouched ==

def test_four_day_stale_shadow_lead_faults_pages_once_and_leaves_the_fold_alone(layout, registry):
    store = EventStore(layout, registry)
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")
    before = canonical_json(fold(registry.events_for_lead(ORPHAN_LEAD)))
    n_events_before = len(registry.events_for_lead(ORPHAN_LEAD))

    notifier = NullNotifier()
    runlog = run_tick(_deps(layout, registry, _one_row_prices, notifier=notifier))

    stale = _stale_faults(registry)
    assert len(stale) == 1
    f = stale[0]
    assert f["key"] == f"lead.stale:{ORPHAN_LEAD}" and f["category"] == "operational"
    assert f["lead"] == ORPHAN_LEAD and f["shadow"] is True and f["age_days"] == 4
    assert "has not ticked since 2026-07-10" in f["message"]
    assert [s["lead"] for s in runlog.stale_leads] == [ORPHAN_LEAD]
    # It PAGES, shadow or not: a plumbing fault about the runner, not a lead state change.
    assert runlog.pushed is True and len(notifier.pushes) == 1
    # ...and no lead event was written: the fold of the lead is byte-identical, it gained no clock.
    assert len(registry.events_for_lead(ORPHAN_LEAD)) == n_events_before
    assert canonical_json(fold(registry.events_for_lead(ORPHAN_LEAD))) == before

    # The next night it is STILL stale (five days now). The message moved, the key did not: no second page.
    notifier2 = NullNotifier()
    runlog2 = run_tick(_deps(layout, registry, _one_row_prices, now=NEXT_NIGHT, run_id="run_stale_2",
                             notifier=notifier2))
    assert _stale_faults(registry)[-1]["age_days"] == 5
    assert runlog2.pushed is False and notifier2.pushes == []


def test_the_push_is_the_stale_fault_and_nothing_else(layout, registry):
    # Attribution, without the rest of the tick: the check alone produces a page-worthy fault that pushes
    # against an empty prior, and does NOT push against itself.
    store = EventStore(layout, registry)
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")
    faults, runlog = [], RunLog(run_id="t", ts=NOW, date=NOW[:10])
    _check_stale_leads(_deps(layout, registry, _one_row_prices), store, NOW, faults, runlog)
    assert [f["key"] for f in faults] == [f"lead.stale:{ORPHAN_LEAD}"]
    assert _compute_push({}, faults, []) is True
    assert _compute_push({}, faults, list(faults)) is False


def test_a_lead_that_ticked_last_night_raises_nothing(layout, registry):
    # The mandatory negative: the healthy case stays silent.
    store = EventStore(layout, registry)
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-13T23:30:06Z")
    runlog = run_tick(_deps(layout, registry, _one_row_prices))
    assert _stale_faults(registry) == [] and runlog.stale_leads == []
    assert runlog.pushed is False


# === the stress-gate exemption (§4a) =================================================================

def test_scan_reports_a_stress_frozen_pass(layout, registry):
    cfg, _ = _cfg()
    frames = {t: pd.DataFrame(json.loads(b)).assign(date=lambda d: pd.to_datetime(d["date"]).dt.date)
              .set_index("date")["adjClose"] for t, b in _crisis_bodies().items()}
    panel = pd.DataFrame(frames)
    emitted = []
    summary = xcorr.scan(panel, {"XLK": "S000000001", "XLU": "S000000002"}, cfg, NOW,
                         {XLKxXLU: "xcorr.tick"}, emitted.append)
    assert summary["stress_frozen"] is True
    assert emitted == []          # the CONTRACT this exemption rests on: an active pair emits nothing


def test_a_stress_frozen_run_raises_no_stale_fault_for_xcorr_leads(layout, registry):
    store = EventStore(layout, registry)
    _seed_xcorr(store, XLKxXLU, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")

    runlog = run_tick(_deps(layout, registry, _crisis_prices))

    assert runlog.sensors["xcorr"] == "ran" and runlog.xcorr_stress_frozen is True
    assert registry.events_for_lead(XLKxXLU, "xcorr.tick")[-1]["ts"] == "2026-07-10T23:30:06Z"  # frozen: no tick
    # The xcorr lead is four days silent and is NOT faulted — its silence is the gate working...
    # ...while the dispersion lead, which the gate does not excuse, still is.
    assert [f["key"] for f in _stale_faults(registry)] == [f"lead.stale:{ORPHAN_LEAD}"]


def test_a_run_where_xcorr_was_skipped_is_not_exempt(layout, registry):
    # No prices at all -> no sector panel -> xcorr 'skipped'. That silence is plumbing, not the gate.
    store = EventStore(layout, registry)
    _seed_xcorr(store, XLKxXLU, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")

    runlog = run_tick(_deps(layout, registry, _no_prices))

    assert runlog.sensors["xcorr"] == "skipped" and runlog.xcorr_stress_frozen is False
    assert [f["key"] for f in _stale_faults(registry)] == [f"lead.stale:{XLKxXLU}"]
    assert _stale_faults(registry)[0]["shadow"] is False


# === the read surface: age is visible ================================================================

def test_board_snapshot_lead_tables_carry_the_last_tick_date(layout, registry):
    from prospector.dashboard import export
    store = EventStore(layout, registry)
    _seed_xcorr(store, XLKxXLU, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-10T23:30:06Z")
    _seed_dispersion(store, ORPHAN_LEAD, spawned="2026-07-01T23:30:00Z", last_tick="2026-07-09T23:30:06Z")
    cfg, _ = _cfg()
    machine = ResolutionMachine(registry, EventStore(layout, registry), None, None)  # read-only queue reader
    md = export.board_snapshot_markdown(registry, views.fold_all_leads(registry), [], machine, cfg, NOW,
                                        "store")
    live = next(l for l in md.splitlines() if l.startswith(f"| {XLKxXLU}"))
    shadow = next(l for l in md.splitlines() if l.startswith(f"| {ORPHAN_LEAD}"))
    assert "| 2026-07-10 |" in live and "| 2026-07-09 |" in shadow
    assert "| lead | display | spawner | latest_z | last_tick |" in md
