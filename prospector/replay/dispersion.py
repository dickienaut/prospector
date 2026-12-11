"""Dispersion gap replay — what the §4b pass WOULD have computed on each night of a gap (source-health R7).

From 2026-11-15 to 2026-12-10 the price source refused most constituent pulls and the dispersion pass
produced nothing. The frozen HOLDINGS and SEC ticker map for every one of those nights are in the store;
the prices are not. This module rebuilds the pass for each night from those frozen inputs plus ONE fresh
pull of constituent prices, and writes a derived record.

Two phases, deliberately separate:

  1. PULL (network). The union of every priceable constituent across the window is pulled ONCE per
     symbol, for the range [warm-up start of the first night, last night], and frozen under the replay
     root. A symbol that already has a frozen file is not pulled again. ~330 pulls for the 2026-11 gap,
     where a pull per symbol per night would be ~8,200.

  2. COMPUTE (offline, pure). For each night and each configured basket: that night's frozen SEC map
     resolves the basket; that night's frozen holdings give the membership; the frozen prices are SLICED
     to the window a live run that night would have pulled (its warm-up start through that date); then
     the SAME functions the live pass uses decide the outcome — `weight_covering_members`,
     `priceable_members`, `priceable_coverage` (the R2 floor), `dispersion.reading`, `schmitt.step`,
     `dispersion.tick_payload`. Schmitt state is walked forward night by night, seeded from each basket's
     real state in the live record on the day before the window, so a revert and re-spawn inside the gap
     is found and not averaged away.

THE OUTPUT IS RICHER THAN THE LIVE RECORD, on purpose. The live system writes a `dispersion.tick` only
while a lead is active; the replay writes the full tick-shaped payload for EVERY basket on EVERY night
(quiet ones too), plus the Schmitt edge that would have fired, one JSON file per basket per night, and a
summary listing every would-have-been spawn and revert and, per basket, the replayed state on the last
night against the live record's.

WHERE IT WRITES. Only under a replay root (`StoreLayout(kind='replay')`, which must sit under `replay/`).
It never opens an EventStore, appends no event, and reads the live store through a READ-ONLY registry and
the frozen `ingest/` files. The live record is not touched.

REGENERABLE. Every output is canonical JSON and carries no wall-clock time, so two runs over the same
frozen inputs are byte-identical. The one date in it — the day a price file was pulled — is fixed when the
file is frozen and never changes.

TWO FIDELITY LIMITS (also in the summary and the command's help):
  - Prices pulled now are ADJUSTED AS OF NOW. Returns are nearly but not provably identical to what a
    live run would have frozen that night.
  - A constituent that has since been delisted or renamed may not pull. It is recorded as a coverage gap
    on each night it was a member. This limit grows with time: run the replay within weeks, not months.
And one about config: the replay computes under TODAY'S config (its hash is recorded), not the config as
it stood on each night.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from prospector.ingest.holdings import (HoldingsIngest, MembershipSnapshot, priceable_coverage,
                                        priceable_members, priced_coverage, weight_covering_members)
from prospector.ingest.prices import PriceIngest, build_panel, guard_live_source
from prospector.primitives.atomic import sha256_file, write_json_atomic
# The live pass's own helpers, imported rather than copied: the universe resolution (R9), the warm-up
# window a run pulls, and the Tiingo symbol form. A second copy of any of these would let the replay
# drift from the pass it claims to reproduce.
from prospector.runner.runner import (_DISPERSION_TRIGGER_TYPES, _dispersion_pull_start, _failure_class,
                                      _tiingo_symbol, _universe_resolution)
from prospector.sensors import dispersion as dispersion_sensor
from prospector.sensors import schmitt
from prospector.sensors.dispersion import dispersion_lead_id
from prospector.store.layout import StoreLayout

MF_NAME = "company_tickers_mf.json"

FIDELITY_LIMITS = (
    "Prices were pulled after the fact and are adjusted as of the pull date. Returns are nearly but not "
    "provably identical to what a live run would have frozen on each night.",
    "A constituent delisted or renamed since the window may not pull; it is recorded as a coverage gap on "
    "each night it was a member. This limit grows with time.",
    "Computed under the config in force when the replay ran (see provenance.config_hash), not the config "
    "as it stood on each night.",
)


class ReplayError(Exception):
    """A replay that cannot proceed at all (a bad window, a layout of the wrong kind)."""


def replay_name(from_date: str, to_date: str) -> str:
    return f"dispersion-{from_date}_{to_date}"


def window_dates(from_date: str, to_date: str) -> list[str]:
    """Every CALENDAR date from `from_date` to `to_date`, inclusive. The live runner fires every night,
    weekends included, so the replay visits every night too (a weekend night re-reads Friday's price
    date, exactly as the live pass did)."""
    start, end = date.fromisoformat(from_date), date.fromisoformat(to_date)
    if end < start:
        raise ReplayError(f"--to {to_date} is before --from {from_date}")
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def _require_replay(layout: StoreLayout) -> None:
    if layout.kind != "replay":
        raise ReplayError(f"a replay writes only under a replay root, not a {layout.kind!r} store")


# --- reading the live store's frozen inputs (never written) --------------------------------------------

def _frozen_mf(live: StoreLayout, night: str) -> dict | None:
    """That night's frozen SEC ticker map, or None if the night has none (no run froze one)."""
    path = live.edgar_path(night, MF_NAME)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_bytes())
    except ValueError:
        return None


def _membership(live: StoreLayout, holdings: HoldingsIngest, series_id: str, ticker: str, night: str,
                cov: float) -> dict:
    """That night's frozen holdings -> the membership the live pass would have used. Returns
    `{path, total_weight, priceable}`; `path` is None when the night has no frozen holdings file."""
    path = holdings.frozen_path(series_id, night, ticker)
    if not path.is_file():
        return {"path": None, "total_weight": 0.0, "priceable": []}
    frame = holdings.load_frozen(series_id, night, ticker)
    members, _ = weight_covering_members(frame, cov)
    return {"path": path, "total_weight": float(frame["weight"].sum()),
            "priceable": priceable_members(members)}


def plan_symbols(live: StoreLayout, cfg: dict, nights: list[str]) -> list[str]:
    """PULL phase, step 1 — the sorted union of every price symbol any basket needed on any night of the
    window, read from the frozen SEC maps and holdings. Pure over the frozen inputs."""
    holdings = HoldingsIngest(live, fetch=_no_fetch)
    cov = float(cfg["dispersion"]["weight_coverage"])
    symbols: set[str] = set()
    for night in nights:
        mf = _frozen_mf(live, night)
        if mf is None:
            continue
        resolved, _ = _universe_resolution(cfg, mf)
        for ticker, series_id in resolved.items():
            try:
                m = _membership(live, holdings, series_id, ticker, night, cov)
            except Exception:
                continue  # an unreadable holdings file is reported per night by `compute`, not here
            symbols.update(_tiingo_symbol(p["ticker"]) for p in m["priceable"])
    return sorted(symbols)


def _no_fetch(url, headers):
    raise ReplayError(f"the replay reads frozen holdings only and must never fetch: {url}")


# --- PULL: one pull per symbol, frozen under the replay root -------------------------------------------

def _frozen_price_file(replay: StoreLayout, source: str, symbol: str) -> Path | None:
    """The frozen pull for `symbol` under the replay root, whatever day it was pulled, or None."""
    base = replay.root / "ingest" / "prices" / source
    if not base.is_dir():
        return None
    hits = sorted(p for p in base.glob(f"*/{symbol}.*") if p.is_file() and not p.name.endswith(".tmp"))
    return hits[0] if hits else None


def pull_prices(replay: StoreLayout, price_ingest: PriceIngest, cfg: dict, symbols: list[str],
                from_date: str, to_date: str) -> dict:
    """PULL phase, step 2 — pull each symbol ONCE for [warm-up start of `from_date`, `to_date`] and
    freeze it under the replay root (`price_ingest` must be built over the replay layout, so
    `PriceIngest.pull`'s freeze-before-parse lands there). A symbol that already has a frozen file is
    NOT pulled again: a second run reads the same bytes, which is what makes its output byte-identical.
    A symbol whose pull fails is recorded by failure class and retried on the next invocation.

    Writes and returns the pull manifest: `{source, start, end, symbols: {symbol: {status, ...}}}`.
    The P1 wall applies as it does live (`guard_live_source`): never pull from a source whose adjusted
    close is unverified."""
    _require_replay(replay)
    source = (cfg.get("prices") or {}).get("primary", "yahoo")
    guard_live_source(source, cfg)
    start = _dispersion_pull_start(from_date, cfg)
    entries: dict[str, dict] = {}
    for symbol in symbols:
        frozen = _frozen_price_file(replay, source, symbol)
        if frozen is None:
            try:
                price_ingest.pull(symbol, source, start, to_date)
            except Exception as e:
                entries[symbol] = {"status": "failed", "class": _failure_class(e)}
                continue
            frozen = _frozen_price_file(replay, source, symbol)
        entries[symbol] = {"status": "frozen", "pulled_on": frozen.parent.name}
    manifest = {"kind": "dispersion.replay.pull", "schema": 1, "source": source, "start": start,
                "end": to_date, "symbols": entries}
    write_json_atomic(replay.replay_manifest_path(), manifest)
    return manifest


def load_manifest(replay: StoreLayout) -> dict | None:
    path = replay.replay_manifest_path()
    return json.loads(path.read_bytes()) if path.is_file() else None


# --- COMPUTE: offline, pure over frozen bytes ----------------------------------------------------------

class _Prices:
    """The frozen pulls under the replay root, parsed lazily and sliced per night."""

    def __init__(self, replay: StoreLayout, source: str):
        self._replay, self._source = replay, source
        self._ingest = PriceIngest(replay, fetch=_no_fetch)
        self._frames: dict[str, pd.DataFrame | None] = {}
        self.pulled_on: dict[str, str] = {}

    def frame(self, symbol: str) -> pd.DataFrame | None:
        if symbol not in self._frames:
            path = _frozen_price_file(self._replay, self._source, symbol)
            if path is None:
                self._frames[symbol] = None
            else:
                self.pulled_on[symbol] = path.parent.name
                self._frames[symbol] = self._ingest.load_frozen(self._source, path.parent.name, symbol)
        return self._frames[symbol]

    def window(self, symbol: str, start: str, end: str) -> pd.DataFrame | None:
        """The rows of `symbol` a pull of [start, end] would have returned — the slice of the one frozen
        pull. Nothing after `end` can reach the caller: that is the no-look-ahead guarantee, and a test
        asserts a slice equals a pull truncated at `end`."""
        frame = self.frame(symbol)
        if frame is None:
            return None
        lo, hi = pd.Timestamp(start), pd.Timestamp(end)
        return frame[(frame["date"] >= lo) & (frame["date"] <= hi)]


def _trigger_state(registry, lead: str, *, before: str | None = None, through: str | None = None):
    """A lead's Schmitt state from the LIVE record as of a moment: the last trigger-relevant event with
    `ts < before` (or `ts <= through`). Returns `(state, last_event)`; no event -> quiet."""
    last = None
    for r in registry.events_for_lead(lead):
        if r["type"] not in _DISPERSION_TRIGGER_TYPES:
            continue
        if before is not None and not r["ts"] < before:
            continue
        if through is not None and not r["ts"] <= through:
            continue
        last = r
    state = schmitt.state_from_last_event_type(last["type"] if last is not None else None)
    return state, ({"type": last["type"], "ts": last["ts"]} if last is not None else None)


def _replay_basket(live: StoreLayout, holdings: HoldingsIngest, prices: _Prices, cfg: dict, night: str,
                   ticker: str, series_id: str, state: str) -> dict:
    """One basket on one night — the live pass's decision sequence over frozen inputs. Returns the
    basket record (without provenance, added by the caller) carrying `state_after`."""
    dcfg = cfg["dispersion"]
    cov = float(dcfg["weight_coverage"])
    floor = float(dcfg.get("min_priced_coverage", 0.90))
    rec = {"status": None, "state_before": state, "state_after": state, "edge": None, "z": None,
           "coverage": None, "tick": None, "holdings_file": None, "holdings_sha256": None, "detail": None,
           "prices_pulled_on": []}

    m = _membership(live, holdings, series_id, ticker, night, cov)
    if m["path"] is None:
        rec["status"] = "no_frozen_holdings"
        return rec
    rec["holdings_file"] = m["path"].name
    rec["holdings_sha256"] = sha256_file(m["path"])
    priceable = m["priceable"]
    if not priceable:
        rec["status"] = "not_priceable"
        return rec

    start = _dispersion_pull_start(night, cfg)          # the window a live run that night pulled
    frames, unpriced, pulled_on = [], [], set()
    for member in priceable:                            # membership order (weight desc) preserved
        symbol = _tiingo_symbol(member["ticker"])
        frame = prices.window(symbol, start, night)
        if frame is None or frame.empty:
            unpriced.append(symbol)
            continue
        pulled_on.add(prices.pulled_on[symbol])
        frame = frame.copy()
        frame["ticker"] = member["identifier"]          # re-key to the CUSIP, as the live pass does
        frames.append(frame)
    coverage = {"required": floor, "achieved": 0.0, "coverage_actual": 0.0, "n_priceable": len(priceable),
                "n_priced": len(frames), "unpriced": unpriced}
    rec["coverage"] = coverage
    rec["prices_pulled_on"] = sorted(pulled_on)         # THIS basket's price files, not the run's
    if not frames:
        rec["status"] = "no_prices"
        return rec
    panel = build_panel(frames)
    priced_ids = set(panel.columns)
    coverage["achieved"] = dispersion_sensor._round(priceable_coverage(priceable, priced_ids))
    coverage["coverage_actual"] = dispersion_sensor._round(
        priced_coverage(priceable, priced_ids, m["total_weight"]))
    if priceable_coverage(priceable, priced_ids) < floor:   # the R2 floor, applied inside the replay
        rec["status"] = "below_coverage"
        return rec

    reading = dispersion_sensor.reading(panel, cfg)
    if reading is None:
        rec["status"] = "no_valid_z"
        return rec
    new_state, edge = schmitt.step(state, reading["z"], float(dcfg["z_in"]), float(dcfg["z_out"]))
    membership = MembershipSnapshot(series_id=series_id, ticker=ticker, as_of=night, source="spdr",
                                    members=priceable, coverage_target=cov,
                                    coverage_actual=coverage["coverage_actual"])
    rec.update(status="scanned", state_after=new_state, edge=edge,
               z=dispersion_sensor._round(reading["z"]),
               tick=dispersion_sensor.tick_payload(series_id, ticker, f"{ticker} split",
                                                   not bool(dcfg["paging"]), reading, membership.members,
                                                   dcfg))
    return rec


def compute(live: StoreLayout, replay: StoreLayout, registry, cfg: dict, cfg_hash: str, from_date: str,
            to_date: str, *, code_tag: str) -> dict:
    """COMPUTE phase — offline and pure over frozen bytes: the live store's frozen SEC maps and holdings
    (read-only), the live registry (read-only: the seed state and the comparison), and the prices frozen
    under the replay root. Opens no socket. Writes one file per basket per night and the summary, all
    canonical JSON, and returns the summary."""
    _require_replay(replay)
    nights = window_dates(from_date, to_date)
    source = (cfg.get("prices") or {}).get("primary", "yahoo")
    holdings = HoldingsIngest(live, fetch=_no_fetch)
    prices = _Prices(replay, source)
    tickers = list((cfg.get("universe") or {}).get("sectors") or [])
    seed_before = f"{from_date}T00:00:00Z"

    state: dict[str, str] = {}          # ticker -> Schmitt state, walked forward
    series_of: dict[str, str] = {}      # ticker -> the series id it last resolved to
    seeded: dict[str, dict] = {}
    edges, by_date = [], {}
    counts: dict[str, int] = {}

    for night in nights:
        mf = _frozen_mf(live, night)
        resolved, unresolved = _universe_resolution(cfg, mf) if mf is not None else ({}, {})
        by_date[night] = {}
        for ticker in tickers:
            series_id = resolved.get(ticker)
            if series_id is not None and ticker not in seeded:
                # Seed ONCE, from the live record as it stood the day before the window.
                s, last = _trigger_state(registry, dispersion_lead_id(series_id), before=seed_before)
                state[ticker], series_of[ticker] = s, series_id
                seeded[ticker] = {"series_id": series_id, "state": s, "live_last_event": last}
            if mf is None:
                rec = {"status": "no_frozen_inputs", "detail": f"no frozen {MF_NAME} for {night}"}
            elif series_id is None:
                rec = {"status": "unresolved", "detail": unresolved.get(ticker)}
            else:
                series_of[ticker] = series_id
                try:
                    rec = _replay_basket(live, holdings, prices, cfg, night, ticker, series_id,
                                         state[ticker])
                except Exception as e:  # one basket's failure never blinds the others (as live, §9g)
                    rec = {"status": "fault", "detail": f"{type(e).__name__}: {e}"}
                state[ticker] = rec.get("state_after", state[ticker])
            before = rec.get("state_before", state.get(ticker))
            record = {
                "kind": "dispersion.replay", "schema": 1, "date": night, "ticker": ticker,
                "series_id": series_id, "lead": dispersion_lead_id(series_id) if series_id else None,
                "status": rec["status"], "detail": rec.get("detail"),
                "state_before": before, "state_after": rec.get("state_after", state.get(ticker)),
                "edge": rec.get("edge"), "z": rec.get("z"), "coverage": rec.get("coverage"),
                "tick": rec.get("tick"),
                "provenance": {
                    "holdings_file": rec.get("holdings_file"),
                    "holdings_sha256": rec.get("holdings_sha256"),
                    "prices_source": source,
                    "prices_pulled_on": rec.get("prices_pulled_on", []),
                    "code_tag": code_tag, "config_hash": cfg_hash,
                },
            }
            write_json_atomic(replay.replay_basket_path(night, ticker), record)
            by_date[night][ticker] = rec["status"]
            counts[rec["status"]] = counts.get(rec["status"], 0) + 1
            if rec.get("edge"):
                edges.append({"date": night, "ticker": ticker, "series_id": series_id,
                              "lead": dispersion_lead_id(series_id), "edge": rec["edge"], "z": rec["z"],
                              "as_of": rec["tick"]["as_of"]})

    live_through = f"{to_date}T23:59:59Z"
    final = []
    for ticker in tickers:
        series_id = series_of.get(ticker)
        if series_id is None:
            final.append({"ticker": ticker, "series_id": None, "lead": None, "seed_state": None,
                          "replayed_state_at_to": None, "live_state_at_to": None, "live_last_event": None,
                          "agrees": None})
            continue
        lead = dispersion_lead_id(series_id)
        live_state, live_last = _trigger_state(registry, lead, through=live_through)
        final.append({"ticker": ticker, "series_id": series_id, "lead": lead,
                      "seed_state": seeded[ticker]["state"], "replayed_state_at_to": state[ticker],
                      "live_state_at_to": live_state, "live_last_event": live_last,
                      "agrees": state[ticker] == live_state})

    manifest = load_manifest(replay) or {}
    pulled = manifest.get("symbols") or {}
    failed: dict[str, int] = {}
    for entry in pulled.values():
        if entry.get("status") == "failed":
            failed[entry.get("class")] = failed.get(entry.get("class"), 0) + 1
    summary = {
        "kind": "dispersion.replay.summary", "schema": 1, "from": from_date, "to": to_date,
        "nights": nights, "baskets": tickers,
        "edges": edges,                               # every would-have-been spawn ('entered') / revert ('exited')
        "status_counts": dict(sorted(counts.items())),
        "by_date": by_date,
        "final_state": final,                         # replayed state on the last night vs the live record's
        "pull": {"source": manifest.get("source"), "start": manifest.get("start"),
                 "end": manifest.get("end"), "symbols": len(pulled),
                 "frozen": sum(1 for e in pulled.values() if e.get("status") == "frozen"),
                 "failed": dict(sorted(failed.items())),
                 "failed_symbols": sorted(s for s, e in pulled.items() if e.get("status") == "failed")},
        "fidelity_limits": list(FIDELITY_LIMITS),
        "provenance": {"code_tag": code_tag, "config_hash": cfg_hash, "prices_source": source,
                       "prices_pulled_on": sorted({prices.pulled_on[s] for s in prices.pulled_on})},
    }
    write_json_atomic(replay.replay_summary_path(), summary)
    return summary
