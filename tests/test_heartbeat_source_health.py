"""Source-health R5 / R6 / R10 / R11 — the heartbeat tells the truth about the week
(docs/decisions/2026-12-11-heartbeat-source-health-and-weekly-cadence.md).

Four heartbeats read OK across the 2026-11 blackout. This file pins the four reasons that can no longer
happen. Tests are OFFLINE (the socket guard fails any real connection).

  R5   Health covers EVERY run since the previous heartbeat, not only the run that sends it, and names
       the fault keys; the body carries a source-health block (nights completed against nights expected,
       a night with events but no run record, baskets scanned, constituent pulls, stale leads).
  R6   every lead that spawned or reverted since the previous heartbeat is listed, shadow included —
       a digest on the existing cadence, never a page.
  R10  the fault list is split by category BEFORE it is limited, so a run's ~20 advisories cannot crowd
       an operational fault out of the body.
  R11  the weekly heartbeat is weekly: the cadence gate counts UTC calendar days.

Leads, faults and price bodies are DECLARED SYNTHETIC (built in this file); the holdings body is the
recorded XLK fixture. House convention: each test builds its own RunnerDeps.
"""

import copy
import json
from pathlib import Path

from prospector.config import load_config
from prospector.dashboard import views
from prospector.ingest.edgar import MF_TICKERS_URL, EdgarClient, EdgarError
from prospector.ingest.holdings import HoldingsIngest
from prospector.ingest.prices import PriceIngest, PriceIngestError
from prospector.primitives.atomic import write_atomic
from prospector.runner import RunnerDeps, email_render, run_tick
from prospector.runner.fault_taxonomy import page_worthy_faults
from prospector.runner.notify import NullNotifier
from prospector.runner.runner import heartbeat_is_due, record_heartbeat_sent
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.sensors.xcorr import xcorr_lead_id
from prospector.store.envelope import SYSTEM_LEAD
from prospector.store.event_store import EventStore

CONFIG = Path("config") / "prospector.yaml"
PREFIX = "[PROS]"
CFG7 = {"schedule": {"heartbeat_cadence_days": 7}}

XLK_ROW = [1001, "S000006415", "C000019213", "XLK"]
XLU_ROW = [1002, "S000006420", "C000019220", "XLU"]
_XLK_HOLDINGS = (Path(__file__).parent / "fixtures" / "holdings" / "XLK_2026-07-02.csv").read_bytes()
# The XLK fixture's weight-covering constituents (the symbols the dispersion pass pulls).
_CONSTITUENTS = ("AAPL", "MSFT", "NVDA", "ADBE", "AVGO", "ORCL", "CRM", "AMD")


def _cfg():
    cfg, cfg_hash = load_config(CONFIG)
    cfg = copy.deepcopy(cfg)
    cfg["universe"]["sectors"] = ["XLK", "XLU"]   # the universe this file's SEC map resolves in full
    return cfg, cfg_hash


def _one_row(url, headers):
    return json.dumps([{"date": "2024-01-01T00:00:00.000Z", "close": 200.0, "adjClose": 100.0,
                        "splitFactor": 1.0}]).encode()


def _refusing(url, headers):
    """The source refuses every CONSTITUENT pull (HTTP 429); the sector grid still answers."""
    if any(f"/DAILY/{t}/" in url.upper() for t in _CONSTITUENTS):
        raise PriceIngestError(f"GET {url} -> HTTP 429", status=429)
    return _one_row(url, headers)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _tick(layout, registry, date, price_fetch, *, heartbeat=False, notifier=None, second="05"):
    now = f"{date}T23:30:{second}Z"
    cfg, cfg_hash = _cfg()
    c = _Clock()
    mf = json.dumps({"fields": ["cik", "seriesId", "classId", "symbol"], "data": [XLK_ROW, XLU_ROW]}).encode()

    def edgar_fetch(url, headers):
        if url == MF_TICKERS_URL:
            return mf
        raise EdgarError(f"no fixture for {url}", status=404)

    edgar = EdgarClient("Test/1.0 (test@example.com)", fetch=edgar_fetch, clock=c,
                        sleep=lambda s: setattr(c, "t", c.t + s),
                        persist=lambda name, body: write_atomic(layout.edgar_path(date, name), body))
    notifier = notifier if notifier is not None else NullNotifier()
    runlog = run_tick(RunnerDeps(
        layout=layout, registry=registry, event_store=EventStore(layout, registry), edgar_client=edgar,
        price_ingest=PriceIngest(layout, fetch=price_fetch, clock=lambda: date, sleep=lambda _s: None,
                                 api_token="tiingo-test-token"),
        holdings_ingest=HoldingsIngest(layout, fetch=lambda u, h: _XLK_HOLDINGS, clock=lambda: date),
        notifier=notifier, cfg=cfg, cfg_hash=cfg_hash, now=now, run_id=f"run_{date}", heartbeat=heartbeat,
        monotonic=lambda: 0.0))
    return runlog, notifier


def _heartbeat_body(notifier) -> str:
    assert len(notifier.heartbeats) == 1
    return email_render.render_heartbeat(notifier.heartbeats[0], PREFIX)[1]


def _health_line(body: str) -> str:
    return next(l for l in body.splitlines() if l.startswith("Health:"))


def _section(body: str, header_prefix: str) -> list[str]:
    """The lines of one body section: from its header to the next blank line."""
    lines = body.splitlines()
    i = next(n for n, l in enumerate(lines) if l.startswith(header_prefix))
    out = []
    for l in lines[i + 1:]:
        if not l.strip():
            break
        out.append(l)
    return out


# === R5: Health covers the whole window, and names what fired ==========================================

def test_a_fault_three_runs_ago_still_reads_degraded_and_is_named(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")          # the previous heartbeat
    first, _ = _tick(layout, registry, "2026-07-10", _refusing)   # the source refuses: it pages that night
    assert first.pushed is True
    assert "prices.source:tiingo:429" in [f["key"] for f in first.faults]
    for date in ("2026-07-11", "2026-07-12"):                     # then two clean nights
        clean, _ = _tick(layout, registry, date, _one_row)
        assert page_worthy_faults(clean.faults) == [] and clean.pushed is False

    # The fourth night is clean too, and it sends the heartbeat.
    last, notifier = _tick(layout, registry, "2026-07-13", _one_row, heartbeat=True)
    assert page_worthy_faults(last.faults) == []                  # nothing wrong with the SENDING run
    body = _heartbeat_body(notifier)

    health = _health_line(body)
    assert health.startswith("Health: DEGRADED — ")
    assert "prices.source:tiingo:429" in health                   # ...and it names the key
    assert "since the last heartbeat" in health
    block = _section(body, "Source health since the last heartbeat (2026-07-09)")
    assert "  · Runs: 4 of 4 nights completed (2026-07-10 to 2026-07-13)." in block
    assert "      – prices.source:tiingo:429 — 1 run(s), 2026-07-10" in block
    # The scan line still counts THIS run honestly: zero faults tonight, DEGRADED for the week.
    assert "0 fault(s) · 0 for review this run." in body.splitlines()[0]


def test_a_clean_window_reads_ok_and_says_what_it_checked(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    _tick(layout, registry, "2026-07-10", _one_row)
    _, notifier = _tick(layout, registry, "2026-07-11", _one_row, heartbeat=True)
    body = _heartbeat_body(notifier)

    assert _health_line(body).startswith("Health: OK · ")
    block = _section(body, "Source health since the last heartbeat (2026-07-09)")
    assert "  · Runs: 2 of 2 nights completed (2026-07-10 to 2026-07-11)." in block
    assert "  · Dispersion baskets this run: 0 of 2 scanned — XLK no_valid_z, XLU no_valid_z." in block
    assert "  · Constituent price pulls this run: 16 of 16 succeeded." in block
    assert "  · Stale active leads: none." in block
    assert "  · Page-worthy faults since the last heartbeat: none." in block
    sensors = next(l for l in block if l.startswith("  · Sensors this run:"))
    assert "dispersion ran" in sensors and "xcorr ran" in sensors


def test_the_sending_runs_own_degradation_shows_in_the_block(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    _, notifier = _tick(layout, registry, "2026-07-10", _refusing, heartbeat=True)
    block = _section(_heartbeat_body(notifier), "Source health since the last heartbeat")

    sensors = next(l for l in block if l.startswith("  · Sensors this run:"))
    assert "dispersion degraded" in sensors                       # the new literal, shown verbatim
    assert "  · Dispersion baskets this run: 0 of 2 scanned — XLK no_prices, XLU no_prices." in block
    assert "  · Constituent price pulls this run: 0 of 16 succeeded." in block


# === R5: a night without a completed run ==============================================================

def test_a_missing_night_shows_the_shortfall_and_degrades_health(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    _tick(layout, registry, "2026-07-10", _one_row)
    # 2026-07-11: no run at all.
    _, notifier = _tick(layout, registry, "2026-07-12", _one_row, heartbeat=True)
    body = _heartbeat_body(notifier)

    assert ("  · Runs: 2 of 3 nights completed (2026-07-10 to 2026-07-12) — no run at all on 2026-07-11."
            in body.splitlines())
    assert _health_line(body).startswith("Health: DEGRADED — 1 night without a completed run · ")


def test_a_killed_run_is_named_events_but_no_run_record(layout, registry):
    # The 2026-11-29 case: a tick started, wrote events, and died before its `finally` wrote the run-log.
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    _tick(layout, registry, "2026-07-10", _one_row)
    store.append({"ts": "2026-07-11T23:30:09Z", "lead": SYSTEM_LEAD, "type": "fault", "schema": 1,
                  "payload": {"subsystem": "mandate", "message": "an advisory the dead run wrote",
                              "category": "review-advisory"}})
    _, notifier = _tick(layout, registry, "2026-07-12", _one_row, heartbeat=True)
    body = _heartbeat_body(notifier)

    runs = next(l for l in body.splitlines() if l.startswith("  · Runs:"))
    assert runs == ("  · Runs: 2 of 3 nights completed (2026-07-10 to 2026-07-12) — NO RUN RECORD for "
                    "2026-07-11 though events were written (a run started and died).")
    assert "1 night without a completed run" in _health_line(body)


# === R5: the view itself, on records it was not written for ===========================================

def test_source_health_marks_what_an_old_run_log_does_not_carry(layout, registry):
    # A run-log from before R1/R3/R4 has no per-basket map, pull counts or stale list. Absent is not
    # healthy: each renders as "not recorded".
    old = {"ts": "2026-07-10T23:30:05Z", "date": "2026-07-10", "run_id": "old",
           "sensors": {"dispersion": "ran", "xcorr": "ran"},
           "faults": [{"subsystem": "ingest.prices", "message": "GET ... 429", "key": "XLK:429",
                       "category": "operational"},
                      {"subsystem": "mandate", "message": "manual review", "category": "review-advisory"}]}
    sh = views.source_health([old], {"2026-07-10"}, "2026-07-09T23:30:06Z", "2026-07-10T23:30:05Z",
                             page_worthy_faults)

    assert sh["latest"]["baskets"] is None and sh["latest"]["pulls"] is None
    assert sh["latest"]["stale_leads"] is None
    # Only the page-worthy fault is named; a key that does not begin with its subsystem is shown beside it.
    assert sh["page_worthy"] == [{"label": "ingest.prices [XLK:429]", "runs": 1, "first": "2026-07-10",
                                  "last": "2026-07-10"}]
    lines = email_render._source_health_lines(sh)
    assert "  · Dispersion baskets this run: not recorded." in lines
    assert "  · Constituent price pulls this run: not recorded." in lines
    assert "  · Stale active leads: not recorded." in lines


def test_source_health_counts_runs_a_fault_appeared_in_and_its_span(layout, registry):
    def log(date, n_runs=1, keys=("prices.source:tiingo:429",)):
        return [{"ts": f"{date}T23:30:0{i}Z", "date": date, "run_id": f"{date}-{i}",
                 "faults": [{"subsystem": "prices.source", "message": "refused", "key": k,
                             "category": "operational"} for k in keys]} for i in range(n_runs)]

    logs = log("2026-07-10") + log("2026-07-11", 2) + log("2026-07-12", keys=())
    sh = views.source_health(logs, set(), "2026-07-09T23:30:06Z", "2026-07-12T23:30:05Z", page_worthy_faults)
    assert sh["page_worthy"] == [{"label": "prices.source:tiingo:429", "runs": 3, "first": "2026-07-10",
                                  "last": "2026-07-11"}]
    assert (sh["nights_expected"], sh["nights_with_run"], sh["runs"]) == (3, 3, 4)   # two runs on one night


def test_stale_leads_are_named_in_the_block(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    lead = dispersion_lead_id("S000099999")       # outside the universe: no pass can reach it
    store.append({"ts": "2026-07-01T23:30:00Z", "lead": lead, "type": "lead.spawned", "schema": 1,
                  "payload": {"spawner": "dispersion", "display": "XLZ split", "shadow": True,
                              "spawned_at": "2026-07-01T23:30:00Z"}})
    store.append({"ts": "2026-07-05T23:30:00Z", "lead": lead, "type": "dispersion.tick", "schema": 1,
                  "payload": {"display": "XLZ split", "z": 3.3}})
    _, notifier = _tick(layout, registry, "2026-07-10", _one_row, heartbeat=True)
    body = _heartbeat_body(notifier)

    assert f"  · STALE active lead: XLZ split ({lead}) — last tick 2026-07-05, 5d ago." in body.splitlines()
    assert f"lead.stale:{lead}" in _health_line(body)


# === R10: the fault list cannot be crowded out ========================================================

def test_an_operational_fault_three_runs_back_survives_23_advisories_a_run(layout, registry):
    store = EventStore(layout, registry)
    store.append({"ts": "2026-07-10T23:30:05Z", "lead": SYSTEM_LEAD, "type": "fault", "schema": 1,
                  "payload": {"subsystem": "prices.source", "message": "tiingo refused 267 of 305",
                              "key": "prices.source:tiingo:429", "category": "operational"}})
    for date in ("2026-07-11", "2026-07-12", "2026-07-13"):       # three runs since, 23 advisories each
        for i in range(23):
            store.append({"ts": f"{date}T23:30:05Z", "lead": SYSTEM_LEAD, "type": "fault", "schema": 1,
                          "payload": {"subsystem": "mandate", "message": f"manual review {date} #{i}",
                                      "category": "review-advisory"}})
    cfg, _ = _cfg()
    ctx = email_render.build_context(registry, [], [], None, cfg, "2026-07-13T23:30:05Z",
                                     faults=[], changed_leads={}, trigger="heartbeat")
    body = email_render.render_heartbeat(ctx, PREFIX)[1]

    operational = _section(body, "Faults (recent) — operational:")
    assert operational == ["  · 2026-07-10T23:30:05Z · prices.source: tiingo refused 267 of 305"]
    advisories = _section(body, "Manual review — advisories")
    assert len(advisories) == 20                                   # still bounded, per category
    op, adv = views.fault_log_by_category(registry, limit=20)
    assert len(op) == 1 and len(adv) == 20 and adv[0]["ts"] == "2026-07-13T23:30:05Z"


# === R11: the weekly heartbeat is weekly ===============================================================

def test_the_seventh_night_is_due_even_when_the_run_starts_a_second_early(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-11-07T23:30:06Z")
    # Six nights later: not yet.
    assert heartbeat_is_due(registry, "2026-11-13T23:30:05Z", CFG7) is False
    # The seventh night, one second EARLIER in the day than last week's send: 6 days 23:59:59 elapsed.
    # `timedelta.days >= 7` read that as 6 and waited an eighth night — every week since 2026-11-07.
    assert heartbeat_is_due(registry, "2026-11-14T23:30:05Z", CFG7) is True
    assert views.heartbeat([], "2026-11-14T23:30:05Z", "2026-11-07T23:30:06Z", floor_days=7)["silence_days"] == 7


def test_the_deadman_view_reads_a_weekly_send_as_on_cadence_not_a_catch_up(layout, registry):
    hb = views.heartbeat([], "2026-11-14T23:30:05Z", "2026-11-07T23:30:06Z", floor_days=7)
    assert (hb["ok"], hb["catch_up"], hb["silence_days"]) == (True, False, 7)
    late = views.heartbeat([], "2026-11-15T23:30:05Z", "2026-11-07T23:30:06Z", floor_days=7)
    assert (late["ok"], late["catch_up"], late["silence_days"]) == (False, True, 8)


def test_edge_a_send_delayed_past_midnight_utc_anchors_the_next_one_a_night_later(layout, registry):
    # KNOWN EDGE, pinned and NOT fixed (Design, 2026-12-11). The heartbeat due on the night of 2026-11-14
    # goes out late, at 00:10 UTC on the 15th. It is dated the 15th, so the following one is due on the
    # 22nd, not the 21st: 7 days 23:20 after the late send, 8 nights after the on-time slot it missed.
    # Each interval is still at most one night over the cadence; the anchor simply moves.
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-11-15T00:10:00Z")
    assert heartbeat_is_due(registry, "2026-11-21T23:30:05Z", CFG7) is False   # the usual seventh night
    assert heartbeat_is_due(registry, "2026-11-22T23:30:05Z", CFG7) is True    # one night later


# === R6: shadow changes ride the heartbeat =============================================================

def test_spawns_and_reverts_since_the_last_heartbeat_are_listed_shadow_included(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    old = xcorr_lead_id(["S000000001", "S000000002"])
    shadow = dispersion_lead_id("S000006415")
    gone = dispersion_lead_id("S000006420")
    # Spawned before the previous heartbeat and unchanged since: NOT in the digest.
    store.append({"ts": "2026-07-01T23:30:00Z", "lead": old, "type": "lead.spawned", "schema": 1,
                  "payload": {"spawner": "xcorr", "display": "XLK×XLU", "shadow": False}})
    # A SHADOW dispersion spawn since: it never paged, by CONTRACT, and it is listed.
    store.append({"ts": "2026-07-11T23:30:05Z", "lead": shadow, "type": "lead.spawned", "schema": 1,
                  "payload": {"spawner": "dispersion", "display": "XLK split", "shadow": True,
                              "spawned_at": "2026-07-11T23:30:05Z"}})
    store.append({"ts": "2026-07-11T23:30:05Z", "lead": shadow, "type": "dispersion.tick", "schema": 1,
                  "payload": {"display": "XLK split", "z": 2.9}})
    # A shadow lead that spawned long ago and REVERTED since.
    store.append({"ts": "2026-06-20T23:30:00Z", "lead": gone, "type": "lead.spawned", "schema": 1,
                  "payload": {"spawner": "dispersion", "display": "XLU split", "shadow": True,
                              "spawned_at": "2026-06-20T23:30:00Z"}})
    store.append({"ts": "2026-07-12T23:30:05Z", "lead": gone, "type": "dispersion.reverted", "schema": 1,
                  "payload": {"display": "XLU split", "z": 0.4}})

    changes = views.lead_changes_since(registry, "2026-07-09T23:30:06Z")
    assert [(c["lead"], c["shadow"], [ch["what"] for ch in c["changes"]]) for c in changes] == [
        (gone, True, ["reverted"]), (shadow, True, ["spawned"])]

    cfg, _ = _cfg()
    ctx = email_render.build_context(registry, views.fold_all_leads(registry), [], None, cfg,
                                     "2026-07-13T23:30:05Z", faults=[], changed_leads={}, trigger="heartbeat")
    digest = _section(email_render.render_heartbeat(ctx, PREFIX)[1],
                      "Lead changes since the last heartbeat (2026-07-09)")
    assert digest == ["  · XLU split [shadow] — reverted 2026-07-12; now reverted, z=—",
                      "  · XLK split [shadow] — spawned 2026-07-11; now active, z=2.9"]


def test_no_changes_since_the_last_heartbeat_says_none(layout, registry):
    store = EventStore(layout, registry)
    record_heartbeat_sent(store, "2026-07-09T23:30:06Z")
    cfg, _ = _cfg()
    ctx = email_render.build_context(registry, [], [], None, cfg, "2026-07-13T23:30:05Z",
                                     faults=[], changed_leads={}, trigger="heartbeat")
    assert _section(email_render.render_heartbeat(ctx, PREFIX)[1],
                    "Lead changes since the last heartbeat") == ["  (none)"]
