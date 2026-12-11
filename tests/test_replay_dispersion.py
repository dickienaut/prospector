"""Source-health R7 — the dispersion gap replay (docs/decisions/2026-12-11-gap-replay-derived-record.md).

`pros replay dispersion --from --to` rebuilds what the §4b pass WOULD have computed on each night of a
past gap, from that night's frozen holdings + SEC map and ONE pull of constituent prices, into a derived
record under `replay/`. Tests are OFFLINE (the socket guard fails any real connection).

How the harness is built — against the unit the system acts on, not a hand-written store:
  - The LIVE store for each scenario is produced by REAL nightly `run_tick`s. Each tick freezes that
    night's SEC map and holdings exactly as production does, so the replay reads what the runner really
    writes (its paths, its file names), not what a test imagined.
  - HEALTHY scenario: the ticks price normally, so the live record holds each night's `dispersion.tick`
    and `dispersion.observation`. The replay over the same nights must reproduce those payloads.
  - OUTAGE scenario: the constituent pulls 429 (the 2026-11-15 incident), so the live record holds the
    frozen inputs and NO dispersion reading. That is the store the replay exists for.

What is pinned here:
  - the replay root is structurally separate (`kind='replay'` must sit under `replay/`; a live layout
    cannot name a replay path; the module refuses any other layout);
  - a replayed night equals what the live pass recorded that night (tick payload, z, coverage);
  - ONE pull per symbol for the whole window, and none when the file is already frozen;
  - a second run is byte-identical;
  - Design's ask (2026-12-11): a night sliced from the single pull equals a pull truncated at that
    night — no later price reaches an earlier night;
  - Schmitt state is seeded from the live record as of the day BEFORE the window and walked forward;
  - the R2 coverage floor is applied and RECORDED (`below_coverage`), a failed symbol is a per-night
    coverage gap, a night with no frozen inputs is recorded, and state carries across all of them;
  - the live store is not touched: every file byte-identical, registry event count unchanged;
  - `pros backup` mirrors `replay/`; the CLI refuses an open window and writes only under `replay/`.

Membership comes through the REAL holdings path (the recorded XLK fixture). The constituent prices are
DECLARED SYNTHETIC: `tests.test_runner_dispersion._constituent_prices`, re-dated to end on the last
replayed night. The synthetic Tiingo fetch honours the URL's `startDate`/`endDate`, as the real one does.
"""

import copy
import hashlib
import json
import re
from pathlib import Path

import pandas as pd
import pytest
from click.testing import CliRunner

from prospector.cli.main import cli
from prospector.config import load_config
from prospector.ingest.edgar import EdgarClient
from prospector.ingest.holdings import HoldingsIngest
from prospector.ingest.prices import PriceIngest, PriceIngestError
from prospector.primitives.atomic import write_atomic
from prospector.replay import dispersion as replay
from prospector.runner import RunnerDeps, run_tick
from prospector.runner.notify import NullNotifier
from prospector.runner.runner import _dispersion_pull_start
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.store.backup import backup_store
from prospector.store.envelope import SYSTEM_LEAD
from prospector.store.event_store import EventStore
from prospector.store.layout import StoreLayout, replay_run_root
from prospector.store.registry import Registry
from tests.test_backup import _bless
from tests.test_runner_dispersion import (CONFIG, XLK_LEAD, XLK_SERIES, XLU_SERIES, _BOTH_ROWS,
                                          _XLK_HOLDINGS, _Clock, _constituent_prices, _edgar_fetch,
                                          _planted_z, _short_body)

N1, N2, N3 = "2026-07-13", "2026-07-14", "2026-07-15"      # Mon, Tue, Wed — three consecutive nights
NIGHTS = [N1, N2, N3]
XLU_LEAD = dispersion_lead_id(XLU_SERIES)
_SYMBOL = re.compile(r"/daily/([^/]+)/prices\?startDate=([0-9-]+)&endDate=([0-9-]+)", re.I)


# --- the synthetic price source (DECLARED SYNTHETIC) -------------------------------------------------

def _prices(fractured=True):
    """The 8 XLK constituents' synthetic series, re-dated so the last row is N3. Same construction and
    seed as the runner tests (a late two-block fracture, or one calm block)."""
    out = {}
    for t, s in _constituent_prices(fractured=fractured).items():
        out[t] = pd.Series(s.to_numpy(), index=pd.bdate_range(end=N3, periods=len(s)))
    return out


def _body(series, start, end) -> bytes:
    rows = series[(series.index >= pd.Timestamp(start)) & (series.index <= pd.Timestamp(end))]
    return json.dumps([{"date": d.strftime("%Y-%m-%dT00:00:00.000Z"), "close": float(p),
                        "adjClose": float(p), "splitFactor": 1.0} for d, p in rows.items()]).encode()


def _source(prices, *, refuse=(), status=404, calls=None):
    """A Tiingo-shaped fetch over the synthetic series that HONOURS the requested date range, as the real
    endpoint does. Symbols in `refuse` raise `status`; any non-constituent (the sector grid) gets a
    benign one-row body. `calls` collects `(symbol, start, end)` for every request."""
    def fetch(url, headers):
        m = _SYMBOL.search(url)
        assert m, f"unexpected price URL: {url}"
        symbol, start, end = m.group(1).upper(), m.group(2), m.group(3)
        if calls is not None:
            calls.append((symbol, start, end))
        if symbol in refuse:
            raise PriceIngestError(f"GET {url} -> HTTP {status}", status=status)
        if symbol not in prices:
            return _short_body()
        return _body(prices[symbol], start, end)
    return fetch


# --- the live store: REAL nightly ticks --------------------------------------------------------------

def _cfg(prices=None):
    """The two-sector universe the served SEC map resolves in full. With `prices`, z_in is bracketed
    under the planted fracture (asserted a REAL departure first) so the driver enters."""
    base, base_hash = load_config(CONFIG)
    cfg = copy.deepcopy(base)
    cfg["universe"]["sectors"] = ["XLK", "XLU"]
    if prices is not None:
        z = _planted_z(prices, cfg)
        assert z >= 2.5, f"the planted panel must genuinely depart, got z={z}"
        cfg["dispersion"]["z_in"] = z * 0.6
        cfg["dispersion"]["z_out"] = 1.0
    return cfg, base_hash


def _live_tick(layout, registry, night, fetch, cfg, cfg_hash):
    """One real nightly run for `night` — freezes that night's SEC map and holdings the way prod does."""
    now = f"{night}T23:30:00Z"
    clock = _Clock()
    edgar = EdgarClient("Test/1.0 (test@example.com)", fetch=_edgar_fetch(_BOTH_ROWS), clock=clock,
                        sleep=lambda s: setattr(clock, "t", clock.t + s),
                        persist=lambda name, body: write_atomic(layout.edgar_path(night, name), body))
    return run_tick(RunnerDeps(
        layout=layout, registry=registry, event_store=EventStore(layout, registry), edgar_client=edgar,
        price_ingest=PriceIngest(layout, fetch=fetch, clock=lambda: night, sleep=lambda _s: None,
                                 api_token="tiingo-test-token"),
        holdings_ingest=HoldingsIngest(layout, fetch=lambda u, h: _XLK_HOLDINGS, clock=lambda: night),
        notifier=NullNotifier(), cfg=cfg, cfg_hash=cfg_hash, now=now, run_id=f"run_{night}",
        monotonic=lambda: 0.0))


def _healthy_live(layout, registry, prices, cfg, cfg_hash, nights=NIGHTS):
    for night in nights:
        runlog = _live_tick(layout, registry, night, _source(prices), cfg, cfg_hash)
        assert runlog.dispersion_baskets == {"XLK": "scanned", "XLU": "scanned"}, runlog.dispersion_baskets


def _outage_live(layout, registry, prices, cfg, cfg_hash, nights=NIGHTS):
    """The incident: every constituent pull is refused with 429; the frozen inputs land, no reading does."""
    for night in nights:
        _live_tick(layout, registry, night, _source(prices, refuse=set(prices), status=429), cfg, cfg_hash)
    # No reading of any kind reached the record on those nights.
    assert registry.events_for_lead(XLK_LEAD, "dispersion.tick") == []
    assert registry.events_for_lead(XLU_LEAD) == []
    assert registry.events_for_lead(SYSTEM_LEAD, "dispersion.observation") == []


# --- the replay --------------------------------------------------------------------------------------

def _replay_layout(live, from_date, to_date):
    return StoreLayout(replay_run_root(live.root, replay.replay_name(from_date, to_date)), kind="replay")


def _pull(live, rl, cfg, fetch, from_date, to_date, *, today="2026-12-11"):
    ingest = PriceIngest(rl, fetch=fetch, clock=lambda: today, sleep=lambda _s: None,
                         api_token="tiingo-test-token")
    symbols = replay.plan_symbols(live, cfg, replay.window_dates(from_date, to_date))
    return symbols, replay.pull_prices(rl, ingest, cfg, symbols, from_date, to_date)


def _run(live, registry, cfg, cfg_hash, fetch, from_date=N1, to_date=N3):
    rl = _replay_layout(live, from_date, to_date)
    _pull(live, rl, cfg, fetch, from_date, to_date)
    summary = replay.compute(live, rl, registry, cfg, cfg_hash, from_date, to_date, code_tag="v-test")
    return rl, summary


def _basket(rl, night, ticker):
    return json.loads(rl.replay_basket_path(night, ticker).read_bytes())


def _tree(root, *, skip=()):
    """{relative path -> sha256} for every file under `root`, minus any top-level dir named in `skip`.

    SQLite's `-shm` / `-wal` sidecars are left out. `-shm` is the WAL reader table: ANY reader of a WAL
    database updates it, the read-only dashboard included, and it holds no record content. The database
    file itself (`registry.sqlite`) IS compared, and the event count is asserted separately."""
    out = {}
    for p in sorted(Path(root).rglob("*")):
        rel = p.relative_to(root)
        if p.is_file() and rel.parts[0] not in skip and not p.name.endswith(("-shm", "-wal")):
            out[rel.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _n_events(registry):
    return registry.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


# === the replay root is structurally separate ========================================================

def test_a_replay_root_must_sit_under_replay_and_a_live_store_may_not(tmp_path):
    live_root = tmp_path / "store"
    ok = StoreLayout(replay_run_root(live_root, "dispersion-a_b"), kind="replay")
    assert ok.root == live_root / "replay" / "dispersion-a_b"
    # Every replay output resolves INSIDE the replay root — never the live events path.
    for path in (ok.replay_basket_path(N1, "XLK"), ok.replay_manifest_path(), ok.replay_summary_path()):
        assert ok.root in path.parents
    with pytest.raises(ValueError, match="must sit under replay/"):
        StoreLayout(live_root, kind="replay")                      # a replay aimed at the live root
    with pytest.raises(ValueError, match="may not sit under replay/"):
        StoreLayout(live_root / "replay" / "x")                    # a live store inside replay/
    live = StoreLayout(live_root)
    for name in ("replay_manifest_path", "replay_summary_path"):
        with pytest.raises(ValueError, match="only under a replay root"):
            getattr(live, name)()
    with pytest.raises(ValueError, match="only under a replay root"):
        live.replay_basket_path(N1, "XLK")


def test_the_replay_refuses_any_layout_that_is_not_a_replay_root(layout, registry):
    cfg, cfg_hash = _cfg()
    with pytest.raises(replay.ReplayError, match="only under a replay root"):
        replay.compute(layout, layout, registry, cfg, cfg_hash, N1, N3, code_tag="v-test")
    with pytest.raises(replay.ReplayError, match="only under a replay root"):
        replay.pull_prices(layout, PriceIngest(layout, fetch=_source({})), cfg, ["AAPL"], N1, N3)
    assert not (layout.root / "replay").exists()
    with pytest.raises(replay.ReplayError, match="before --from"):
        replay.window_dates(N3, N1)


# === a replayed night equals what the live pass recorded =============================================

def test_a_replayed_night_reproduces_what_the_live_pass_recorded(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    _healthy_live(layout, registry, prices, cfg, cfg_hash)
    live_ticks = {json.loads(r["payload"])["as_of"]: json.loads(r["payload"])
                  for r in registry.events_for_lead(XLK_LEAD, "dispersion.tick")}
    live_obs = {(o["series_id"], o["as_of"]): o for o in
                (json.loads(r["payload"]) for r in
                 registry.events_for_lead(SYSTEM_LEAD, "dispersion.observation"))}
    assert sorted(live_ticks) == NIGHTS                    # the live lead spawned on N1 and ticked nightly

    rl, summary = _run(layout, registry, cfg, cfg_hash, _source(prices))

    for night in NIGHTS:
        rec = _basket(rl, night, "XLK")
        assert rec["status"] == "scanned" and rec["series_id"] == XLK_SERIES and rec["lead"] == XLK_LEAD
        # THE claim: the replayed tick is the payload the live pass wrote that night, field for field.
        assert rec["tick"] == live_ticks[night]
        obs = live_obs[(XLK_SERIES, night)]
        assert rec["z"] == obs["z"] and rec["tick"]["q"] == obs["q"]
        assert rec["coverage"]["coverage_actual"] == obs["coverage_actual"]
        assert rec["coverage"]["achieved"] == 1.0 and rec["coverage"]["unpriced"] == []
        frozen = HoldingsIngest(layout).frozen_path(XLK_SERIES, night, "XLK")   # what the tick froze
        assert rec["provenance"]["holdings_file"] == frozen.name
        assert rec["provenance"]["holdings_sha256"] == hashlib.sha256(frozen.read_bytes()).hexdigest()
        assert rec["provenance"]["prices_pulled_on"] == ["2026-12-11"]
        assert rec["provenance"]["code_tag"] == "v-test" and rec["provenance"]["config_hash"] == cfg_hash
    # Walked forward from the state BEFORE the window (quiet): the in-window live spawn is not the seed.
    assert [(_basket(rl, n, "XLK")["state_before"], _basket(rl, n, "XLK")["edge"],
             _basket(rl, n, "XLK")["state_after"]) for n in NIGHTS] == [
        ("quiet", "entered", "active"), ("active", None, "active"), ("active", None, "active")]
    assert [(e["date"], e["ticker"], e["edge"]) for e in summary["edges"]] == [
        (N1, "XLK", "entered"), (N1, "XLU", "entered")]
    assert summary["status_counts"] == {"scanned": 6}
    xlk = next(f for f in summary["final_state"] if f["ticker"] == "XLK")
    assert (xlk["seed_state"], xlk["replayed_state_at_to"], xlk["live_state_at_to"]) == (
        "quiet", "active", "active")
    assert xlk["agrees"] is True and xlk["live_last_event"]["type"] == "dispersion.tick"
    assert len(summary["fidelity_limits"]) == 3


# === the incident: the live record has no reading, the replay recovers one ===========================

def test_an_outage_is_replayed_and_the_live_store_is_not_touched(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    before_files, before_events = _tree(layout.root), _n_events(registry)

    readonly = Registry(layout.registry_path(), readonly=True)     # as the command opens it
    try:
        rl, summary = _run(layout, readonly, cfg, cfg_hash, _source(prices))
    finally:
        readonly.close()

    # What the gap hid: the basket would have spawned on the first night and stayed active.
    assert [(e["date"], e["ticker"], e["edge"]) for e in summary["edges"]] == [
        (N1, "XLK", "entered"), (N1, "XLU", "entered")]
    assert _basket(rl, N3, "XLK")["tick"]["split_membership"]       # the generous payload, every night
    xlk = next(f for f in summary["final_state"] if f["ticker"] == "XLK")
    assert (xlk["replayed_state_at_to"], xlk["live_state_at_to"], xlk["agrees"]) == ("active", "quiet", False)
    assert xlk["live_last_event"] is None
    # The live record is untouched: every pre-existing file byte-identical, no event appended, and
    # everything new sits under replay/.
    assert _tree(layout.root, skip=("replay",)) == before_files
    assert _n_events(registry) == before_events
    assert set(_tree(layout.root)) - set(before_files) == {
        f"replay/{rl.root.name}/{rel}" for rel in _tree(rl.root)}
    assert not list((layout.root / "replay").rglob("events"))


# === one pull per symbol, none when frozen ===========================================================

def test_each_symbol_is_pulled_once_for_the_whole_window_and_never_again(layout, registry):
    prices = _prices(fractured=False)
    cfg, cfg_hash = _cfg()
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    rl = _replay_layout(layout, N1, N3)
    calls = []

    symbols, manifest = _pull(layout, rl, cfg, _source(prices, calls=calls), N1, N3)

    assert symbols == sorted(prices)                               # the union over both baskets, 8 names
    # ONE request per symbol — not one per symbol per night — for [warm-up of the FIRST night, last night].
    assert sorted(calls) == [(s, _dispersion_pull_start(N1, cfg), N3) for s in symbols]
    assert manifest["start"] == _dispersion_pull_start(N1, cfg) and manifest["end"] == N3
    assert all(e == {"status": "frozen", "pulled_on": "2026-12-11"} for e in manifest["symbols"].values())
    frozen = _tree(rl.root)

    # A second invocation, on a LATER day, with a source that would now return different bytes: nothing
    # is requested and nothing changes. The frozen pull is the replay's substrate.
    def changed(url, headers):
        raise AssertionError(f"a frozen symbol was pulled again: {url}")
    _, again = _pull(layout, rl, cfg, changed, N1, N3, today="2027-01-05")
    assert again == manifest and _tree(rl.root) == frozen


def test_a_symbol_that_failed_to_pull_is_retried_on_the_next_invocation(layout, registry):
    prices = _prices(fractured=False)
    cfg, cfg_hash = _cfg()
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    rl = _replay_layout(layout, N1, N3)

    _, first = _pull(layout, rl, cfg, _source(prices, refuse={"AMD"}, status=429), N1, N3)
    assert first["symbols"]["AMD"] == {"status": "failed", "class": "429"}
    calls = []
    _, second = _pull(layout, rl, cfg, _source(prices, calls=calls), N1, N3)
    assert [c[0] for c in calls] == ["AMD"]                         # only the one that failed
    assert second["symbols"]["AMD"]["status"] == "frozen"


# === regenerable: a second run is byte-identical =====================================================

def test_a_second_run_is_byte_identical(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    rl, _ = _run(layout, registry, cfg, cfg_hash, _source(prices))
    first = _tree(rl.root)
    assert len(first) == 8 + 1 + 6 + 1          # 8 price files, the manifest, 6 basket-nights, the summary

    def changed(url, headers):
        raise AssertionError(f"the second run must read frozen bytes only: {url}")
    _pull(layout, rl, cfg, changed, N1, N3, today="2027-03-01")
    replay.compute(layout, rl, registry, cfg, cfg_hash, N1, N3, code_tag="v-test")

    assert _tree(rl.root) == first
    # No wall-clock time anywhere in the outputs: the only date that is not a replayed night is the day
    # the price files were frozen.
    for rel in first:
        if rel.endswith(".json") and not rel.startswith("ingest/"):
            assert "2027" not in (rl.root / rel).read_text()


# === Design's ask: a night sliced from the single pull equals a pull truncated at that night =========

def test_a_night_sliced_from_the_single_pull_equals_a_pull_truncated_at_that_night(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    # Replay A holds prices through N3; replay B was pulled with the source truncated at N1.
    wide, _ = _run(layout, registry, cfg, cfg_hash, _source(prices), N1, N3)
    narrow, _ = _run(layout, registry, cfg, cfg_hash, _source(prices), N1, N1)
    assert wide.root != narrow.root

    # (1) The frame the compute phase sees for N1, per symbol: the slice of the wide pull IS the
    #     truncated pull — same rows, same values, and nothing dated after N1.
    start = _dispersion_pull_start(N1, cfg)
    sliced, truncated = replay._Prices(wide, "tiingo"), replay._Prices(narrow, "tiingo")
    for symbol in sorted(prices):
        a = sliced.window(symbol, start, N1).reset_index(drop=True)
        b = truncated.frame(symbol).reset_index(drop=True)
        pd.testing.assert_frame_equal(a, b)
        assert a["date"].max() == pd.Timestamp(N1)
        assert sliced.frame(symbol)["date"].max() == pd.Timestamp(N3)   # the wide pull does hold later rows
    # (2) And so the night's whole record is byte-identical between the two replays: N2 and N3 prices
    #     (which move the z — the three nights' z differ) cannot reach N1.
    for ticker in ("XLK", "XLU"):
        assert (wide.replay_basket_path(N1, ticker).read_bytes()
                == narrow.replay_basket_path(N1, ticker).read_bytes())
    zs = [_basket(wide, n, "XLK")["z"] for n in NIGHTS]
    assert len(set(zs)) == 3, f"later nights must carry different readings for this test to bite: {zs}"
    assert [_basket(wide, n, "XLK")["tick"]["as_of"] for n in NIGHTS] == NIGHTS


# === Schmitt state: seeded from the live record before the window, walked forward ====================

def test_state_is_seeded_from_the_live_record_before_the_window_and_walked_forward(layout, registry):
    # The live record says XLK was ACTIVE going into the gap (spawned two weeks earlier); XLU was not.
    store = EventStore(layout, registry)
    store.append({"ts": "2026-07-01T23:30:00Z", "lead": XLK_LEAD, "type": "lead.spawned",
                  "payload": {"spawner": "dispersion", "shadow": True, "series_id": XLK_SERIES,
                              "spawned_at": "2026-07-01T23:30:00Z"}, "schema": 1})
    prices = _prices(fractured=False)                               # calm: z sits far under z_out
    cfg, cfg_hash = _cfg()
    _outage_live(layout, registry, prices, cfg, cfg_hash)

    rl, summary = _run(layout, registry, cfg, cfg_hash, _source(prices))

    assert abs(_basket(rl, N1, "XLK")["z"]) < cfg["dispersion"]["z_out"]
    # XLK: seeded active, so the first calm night is a would-have-been REVERT, then quiet.
    assert [(_basket(rl, n, "XLK")["state_before"], _basket(rl, n, "XLK")["edge"]) for n in NIGHTS] == [
        ("active", "exited"), ("quiet", None), ("quiet", None)]
    # XLU: same prices, seeded quiet — no edge at all. The difference is the seed alone.
    assert [(_basket(rl, n, "XLU")["state_before"], _basket(rl, n, "XLU")["edge"]) for n in NIGHTS] == [
        ("quiet", None)] * 3
    assert [(e["date"], e["ticker"], e["edge"]) for e in summary["edges"]] == [(N1, "XLK", "exited")]
    xlk = next(f for f in summary["final_state"] if f["ticker"] == "XLK")
    # The live record still shows the lead active at --to (it never ticked again): the replay disagrees.
    assert (xlk["seed_state"], xlk["replayed_state_at_to"], xlk["live_state_at_to"], xlk["agrees"]) == (
        "active", "quiet", "active", False)
    assert xlk["live_last_event"] == {"type": "lead.spawned", "ts": "2026-07-01T23:30:00Z"}
    # Quiet baskets still get the full payload — richer than the live record, on purpose.
    assert _basket(rl, N3, "XLU")["status"] == "scanned" and _basket(rl, N3, "XLU")["tick"]["split_membership"]


# === coverage: the floor is applied and recorded; a failed symbol is a per-night gap =================

def test_the_coverage_floor_is_applied_inside_the_replay_and_recorded(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    _outage_live(layout, registry, prices, cfg, cfg_hash)
    gone = {"AAPL", "MSFT", "NVDA"}                                 # since delisted: they no longer pull

    rl, summary = _run(layout, registry, cfg, cfg_hash, _source(prices, refuse=gone, status=404))

    assert summary["pull"]["failed"] == {"404": 3} and summary["pull"]["failed_symbols"] == sorted(gone)
    assert summary["status_counts"] == {"below_coverage": 6} and summary["edges"] == []
    for night in NIGHTS:
        rec = _basket(rl, night, "XLK")
        # Recorded, not silently skipped — and not scanned on the survivors (the R2 point).
        assert rec["status"] == "below_coverage" and rec["tick"] is None and rec["z"] is None
        assert rec["coverage"]["achieved"] < rec["coverage"]["required"] == 0.90
        assert rec["coverage"]["unpriced"] == sorted(gone) and rec["coverage"]["n_priced"] == 5
        assert (rec["state_before"], rec["state_after"], rec["edge"]) == ("quiet", "quiet", None)


def test_a_single_missing_constituent_is_a_reported_gap_and_the_basket_still_scans(layout, registry):
    prices = _prices(fractured=False)
    cfg, cfg_hash = _cfg()
    _outage_live(layout, registry, prices, cfg, cfg_hash)

    rl, summary = _run(layout, registry, cfg, cfg_hash, _source(prices, refuse={"AMD"}, status=404))

    rec = _basket(rl, N2, "XLK")
    assert rec["status"] == "scanned"
    assert rec["coverage"]["unpriced"] == ["AMD"] and rec["coverage"]["n_priced"] == 7
    assert 0.90 <= rec["coverage"]["achieved"] < 1.0
    assert rec["tick"]["n_constituents"] == 7                       # the matrix it was computed on
    assert summary["pull"]["failed_symbols"] == ["AMD"]


def test_nights_without_frozen_inputs_are_recorded_and_state_carries_across_them(layout, registry):
    prices = _prices(fractured=True)
    cfg, cfg_hash = _cfg(prices)
    # No run at all on N2 (a killed or missed night): nothing frozen for it.
    _outage_live(layout, registry, prices, cfg, cfg_hash, nights=[N1, N3])
    # And on N3 the XLU holdings file is missing.
    HoldingsIngest(layout).frozen_path(XLU_SERIES, N3, "XLU").unlink()

    rl, summary = _run(layout, registry, cfg, cfg_hash, _source(prices))

    assert summary["by_date"] == {N1: {"XLK": "scanned", "XLU": "scanned"},
                                  N2: {"XLK": "no_frozen_inputs", "XLU": "no_frozen_inputs"},
                                  N3: {"XLK": "scanned", "XLU": "no_frozen_holdings"}}
    assert _basket(rl, N2, "XLK")["detail"] == f"no frozen company_tickers_mf.json for {N2}"
    # The state entered on N1 survives the empty night: N3 is `active`, not a second spawn.
    assert (_basket(rl, N2, "XLK")["state_before"], _basket(rl, N2, "XLK")["state_after"]) == ("active", "active")
    assert (_basket(rl, N3, "XLK")["state_before"], _basket(rl, N3, "XLK")["edge"]) == ("active", None)
    assert [(e["date"], e["ticker"]) for e in summary["edges"]] == [(N1, "XLK"), (N1, "XLU")]


# === backup: replay/ is mirrored =====================================================================

def test_pros_backup_mirrors_the_replay_tree(layout, registry, tmp_path):
    prices = _prices(fractured=False)
    cfg, cfg_hash = _cfg()
    _outage_live(layout, registry, prices, cfg, cfg_hash, nights=[N1])
    rl, _ = _run(layout, registry, cfg, cfg_hash, _source(prices), N1, N1)
    target = _bless(tmp_path / "hdd")

    report = backup_store(layout, [target])

    assert report.failures == []
    mirrored = _tree(target / "replay" / rl.root.name)
    # The pulled prices cannot be re-fetched as they were — they, the per-night files and the summary
    # all reach the mirror.
    assert mirrored == _tree(rl.root) and len(mirrored) == 8 + 1 + 2 + 1


# === the command =====================================================================================

def test_pros_replay_dispersion_no_pull_writes_only_under_replay(layout, registry, store_root):
    store = EventStore(layout, registry)
    store.append({"ts": "2026-07-01T00:00:00Z", "lead": SYSTEM_LEAD, "type": "config.changed",
                  "payload": {"diff": {}}, "schema": 1})
    before_files, before_events = _tree(layout.root), _n_events(registry)

    result = CliRunner().invoke(cli, ["replay", "dispersion", "--from", N1, "--to", N2, "--no-pull",
                                      "--store", str(store_root)])

    assert result.exit_code == 0, result.output
    root = store_root / "replay" / f"dispersion-{N1}_{N2}"
    summary = json.loads((root / "summary.json").read_bytes())
    # An empty store has no frozen inputs: every basket-night says so, and nothing is invented.
    n_baskets = len(summary["baskets"])
    assert n_baskets == 11 and summary["status_counts"] == {"no_frozen_inputs": 2 * n_baskets}
    assert len(list((root / "baskets").rglob("*.json"))) == 2 * n_baskets
    assert "no spawn or revert would have fired" in result.output
    assert _tree(layout.root, skip=("replay",)) == before_files and _n_events(registry) == before_events


@pytest.mark.parametrize("args, message", [
    (["--from", "2026-07-13", "--to", "2099-01-01"], "not in the past"),      # an open window
    (["--from", "2026-07-15", "--to", "2026-07-13"], "is before --from"),     # reversed
])
def test_pros_replay_dispersion_refuses_an_open_or_reversed_window(layout, registry, store_root, args,
                                                                   message):
    result = CliRunner().invoke(cli, ["replay", "dispersion", *args, "--no-pull", "--store", str(store_root)])
    assert result.exit_code != 0 and message in result.output
    assert not (store_root / "replay").exists()


def test_pros_replay_dispersion_says_why_when_the_registry_cannot_be_read(layout, registry, store_root):
    # A registry the read-only connection cannot read must be a sentence and a non-zero exit BEFORE any
    # pull — never a traceback, and never a fallback to a writable connection on the live record. (The
    # case met in practice is macOS's SQLite refusing a WAL database with no -shm sidecar; whether that
    # open fails depends on the SQLite build, so the unreadable file here is one every build rejects.)
    registry.close()
    for sidecar in ("registry.sqlite-shm", "registry.sqlite-wal"):
        (store_root / sidecar).unlink(missing_ok=True)
    (store_root / "registry.sqlite").write_bytes(b"not a sqlite database " * 64)

    result = CliRunner().invoke(cli, ["replay", "dispersion", "--from", N1, "--to", N2,
                                      "--store", str(store_root)])

    assert result.exit_code == 1 and "cannot read the live registry read-only" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert not (store_root / "replay").exists()                    # nothing pulled, nothing written
    assert (store_root / "registry.sqlite").read_bytes() == b"not a sqlite database " * 64
