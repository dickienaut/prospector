"""Replay — recompute a PAST window of a sensor from frozen inputs into a derived record (source-health R7).

A replay answers "what would this sensor have computed on those nights" after a gap. It is NOT the live
record: it writes only under `replay/` in the store (StoreLayout kind='replay'), never under `events/`,
and it appends no event. It is regenerable — the same frozen inputs give byte-identical output — and it
can be deleted and re-run if the code is later found wrong. That property is the reason it is kept out
of the append-only record.

It is the second recompute-on-demand command after `pros backtest`, admitted under the "No run-now
surfaces" rule by `docs/decisions/2026-12-11-gap-replay-derived-record.md`: it recomputes a CLOSED past
window into a separate tree, and never recomputes or captures the live record on demand.
"""
