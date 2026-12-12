"""Store layout — the §7 tree, shared by the local root and the S3 mirror (spec §7, CONTRACT).

    events/{lead}/{ts}_{type}_{uuid}.json      append-only fossil record — live observations ONLY
    snapshots/{lead}/{ts}.json                 materialized folds
    captures/{lead}/{ts}/...                   raw discourse (milestone 6)
    ingest/prices/{source}/{date}/...          frozen substrate
    ingest/holdings/{series_id}/{date}/...
    ingest/prospectus/{series_id}/{accession}/...   frozen mandate text per filing (milestone 4)
    ingest/prospectus_headers/{accession}/...        frozen SGML submission header (series/class coverage, B1)
    ingest/soi/{series_id}/{accession}/...          frozen industry-grouped Schedule of Investments (§4c resolver)
    ingest/edgar/{date}/...
    ingest/etfdb/{date}/...                    (milestone 4)
    registry/funds/{series_id}.json            versioned fund registry objects
    baselines/{date}/...
    runs/{date}_{run_id}.json                  per-tick operational run-log (milestone 5, §9g)
    registry.sqlite                            WAL index — uploaded only via .backup snapshot
    backtest/                                  synthetic history — NEVER under events/ (CONTRACT)
    replay/{name}/                             derived recompute of a past window from frozen inputs —
                                               regenerable, NEVER under events/ (source-health R7)
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from prospector.store.envelope import parse_ts


def ts_compact(ts: str) -> str:
    """ISO-8601 UTC -> filename-safe compact form: 2026-07-14T13:00:00Z -> 20260714T130000Z.
    (Colons are legal in S3 keys but hostile everywhere else; the envelope `ts` field itself
    stays full ISO.)

    Sub-second precision is preserved (S2): a whole-second ts stays `…130000Z` (backward-compatible),
    but a ts carrying microseconds appends them (`…130000_123456Z`), so two instants in the SAME
    wall-clock second produce DISTINCT compact forms. Without this the runner's reactive policy could
    snapshot one lead twice in the same second (a state change), both would map to
    `snapshots/{lead}/{ts}.json`, and the second write would hit write_snapshot's divergence check ->
    SnapshotDivergenceError aborts the run. The form stays filename-safe (digits + `T`/`_`/`Z`, no
    colon) and losslessly REVERSIBLE — `ts_from_compact` (below) is its inverse. Appending microseconds
    never changes the whole-second form, so old whole-second filenames still round-trip."""
    dt = parse_ts(ts)
    base = dt.strftime("%Y%m%dT%H%M%S")
    if dt.microsecond:
        base += f"_{dt.microsecond:06d}"
    return base + "Z"


def ts_from_compact(stem: str) -> str:
    """Inverse of `ts_compact`: a compact snapshot-filename stem -> its ISO-8601 UTC `ts`.
    `20260714T130000Z` -> `2026-07-14T13:00:00Z`; the sub-second form `20260714T130000_123456Z`
    -> `2026-07-14T13:00:00.123456Z`. Raises ValueError on a stem that is not a compact ts, so
    `pros store reindex` counts a foreign/garbage file as skipped (never a crash).

    ts_compact and ts_from_compact MUST stay inverses: a reactive snapshot's filename is the ONLY
    carrier of its ts — write_snapshot stores the fold state in the file, never the ts — so reindex
    reconstructs it here. Keeping the two together is deliberate: the inverse was once missing while
    ts_compact grew the sub-second form, and reindex silently skipped every sub-second snapshot."""
    if not stem.endswith("Z"):
        raise ValueError(f"not a compact ts (no trailing Z): {stem!r}")
    whole, sep, micro = stem[:-1].partition("_")
    dt = datetime.strptime(whole, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    if sep:  # sub-second form: 6-digit microseconds after the underscore (int() range-checks 0..999999)
        dt = dt.replace(microsecond=int(micro))
        return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


class StoreLayout:
    def __init__(self, root: Path, kind: str = "live"):
        """kind: 'live', 'backtest' or 'replay'. Separation is structural (spec §7): a live store may
        not sit under backtest/ or replay/, a backtest store must sit under backtest/, and a replay
        root must sit under replay/. So a replay can never be pointed at the live events path — the
        layout that would do it cannot be constructed (source-health R7; mirrors the backtest guard)."""
        self.root = Path(root)
        self.kind = kind
        under_backtest = "backtest" in self.root.parts
        under_replay = "replay" in self.root.parts
        if kind == "live" and under_backtest:
            raise ValueError(
                f"live store root may not sit under backtest/: {self.root} "
                "(use backtest_run_root() + kind='backtest')")
        if kind == "live" and under_replay:
            raise ValueError(
                f"live store root may not sit under replay/: {self.root} "
                "(use replay_run_root() + kind='replay')")
        if kind == "backtest" and not under_backtest:
            raise ValueError(f"backtest store root must sit under backtest/: {self.root}")
        if kind == "replay" and not under_replay:
            raise ValueError(f"replay root must sit under replay/: {self.root}")
        if kind not in ("live", "backtest", "replay"):
            raise ValueError(f"unknown store kind: {kind!r}")

    def registry_path(self) -> Path:
        return self.root / "registry.sqlite"

    def event_path(self, lead: str, ts: str, type: str, event_id: str) -> Path:
        return self.root / "events" / lead / f"{ts_compact(ts)}_{type}_{event_id}.json"

    def snapshot_path(self, lead: str, ts: str) -> Path:
        return self.root / "snapshots" / lead / f"{ts_compact(ts)}.json"

    def prices_path(self, source: str, date: str, name: str) -> Path:
        return self.root / "ingest" / "prices" / source / date / name

    def holdings_path(self, series_id: str, date: str, name: str) -> Path:
        return self.root / "ingest" / "holdings" / series_id / date / name

    def prospectus_path(self, series_id: str, accession: str, name: str) -> Path:
        # Keyed on the filing ACCESSION, not a pull-date (§7, rev9): the mandate-diff needs every
        # version kept immutably so it can diff the stated strategy across accessions — a blob per
        # accession is append-only by construction, never a mutable FundEntry field.
        return self.root / "ingest" / "prospectus" / series_id / accession / name

    def prospectus_header_path(self, accession: str, name: str) -> Path:
        # Keyed on the ACCESSION alone (NOT series_id, unlike prospectus_path): the SGML submission header
        # is series-independent — the same bytes declare the coverage for every series the filing lists —
        # so it is frozen ONCE per accession, and the coverage-aware mandate prior walk reuses that one copy
        # across a trust's series. Frozen so `series_classes` re-reads it (freeze-once) instead of re-fetching.
        return self.root / "ingest" / "prospectus_headers" / accession / name

    def soi_path(self, series_id: str, accession: str, name: str) -> Path:
        # Keyed on the filing ACCESSION, like prospectus_path (§7): the industry-grouped Schedule of
        # Investments is frozen per accession so the derived sector concentration is a pure function of
        # the frozen bytes (extract-on-read, re-derivable by a later parser). The live fetch that writes
        # here is the M5 EDGAR-SOI-fetch slice (fetch-on-cadence); the read side is exercised now via the
        # hand-frozen fixtures. Test fixtures are NEVER refreshed by that fetch (offline-determinism).
        return self.root / "ingest" / "soi" / series_id / accession / name

    def captures_path(self, lead: str, ts: str, name: str) -> Path:
        # §6 discourse capture (milestone 6): raw web_search result blocks + fetched page text, frozen
        # per (lead, tick) under captures/{lead}/{ts}/query_{n}.json. Keyed on the LEAD (the structural
        # hit that triggered the capture) and the tick `ts` (compact form, like snapshots), so v2 can
        # thaw backward through the archive. Index-less (like ingest/) — the queryable index is the
        # `capture.stored` event; the blobs stay on disk/S3. This module is the SINGLE choke point for
        # capture paths (the never-read-wall test allows the `captures` token ONLY here + the writer).
        return self.root / "captures" / lead / ts_compact(ts) / name

    def edgar_path(self, date: str, name: str) -> Path:
        return self.root / "ingest" / "edgar" / date / name

    def fund_path(self, series_id: str) -> Path:
        return self.root / "registry" / "funds" / f"{series_id}.json"

    def baselines_path(self, date: str, name: str) -> Path:
        return self.root / "baselines" / date / name

    def runs_path(self, date: str, run_id: str) -> Path:
        # One run-log object per tick (spec §9g): operational telemetry, NOT a lead event. The
        # date prefix keeps a day's runs adjacent; the run_id makes the name unique within a day.
        # The runs/ tree is the truth; the `runs` index table (runner/runlog.py) is queryable over it.
        return self.root / "runs" / f"{date}_{run_id}.json"

    def events_root(self) -> Path:
        return self.root / "events"

    # --- replay outputs (source-health R7). Each refuses any layout that is not kind='replay', so the
    # derived record has ONE possible home and it is never the live tree.
    def _replay_only(self) -> None:
        if self.kind != "replay":
            raise ValueError(f"replay outputs are written only under a replay root, not a {self.kind!r} store")

    def replay_basket_path(self, date: str, ticker: str) -> Path:
        self._replay_only()
        return self.root / "baskets" / date / f"{ticker}.json"

    def replay_manifest_path(self) -> Path:
        self._replay_only()
        return self.root / "pull.json"

    def replay_summary_path(self) -> Path:
        self._replay_only()
        return self.root / "summary.json"

    def runs_root(self) -> Path:
        return self.root / "runs"

    def snapshots_root(self) -> Path:
        return self.root / "snapshots"


def replay_run_root(live_root: Path, name: str) -> Path:
    """Root for one replay: {live_root}/replay/{name}/ (e.g. `dispersion-2026-11-15_2026-12-10`) — a
    separate tree beside backtest/, holding the prices it pulled, one file per basket per date, and a
    summary. Derived and regenerable: it can be deleted and re-run. Writing it under the live events/ is
    impossible by construction (StoreLayout kind='replay'), not by convention."""
    return Path(live_root) / "replay" / name


def backtest_run_root(live_root: Path, run_stamp: str) -> Path:
    """Root for a backtest run's own store: {live_root}/backtest/run_{stamp}/ — a whole separate
    tree (own events/, own registry.sqlite). Writing synthetic history under the live events/
    is impossible by construction, not by convention."""
    return Path(live_root) / "backtest" / f"run_{run_stamp}"
