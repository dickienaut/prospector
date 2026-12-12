# `prospector/replay/` — recompute a closed past window from frozen inputs

This package rebuilds what a sensor pass **would have computed** on each night of a past gap, from the
inputs the store froze on those nights, into a **derived record under `replay/`**. It is offline in its
compute phase and **walled off from the live fossil record**. It is invoked only by
`pros replay dispersion --from … --to … [--no-pull]`, never by the runner.

Built for the 2026-11-15..12-10 dispersion blackout (source-health R7). Decision record:
`docs/decisions/2026-12-11-gap-replay-derived-record.md`.

## The CONTRACT that shapes everything here

Replays write **ONLY under `replay/`** — each gets its own root (`replay/dispersion-<from>_<to>/`).
The guard is **structural** (`StoreLayout(kind="replay")`), not a conditional. A replay **appends no
event**, opens the live registry **read-only**, and reads frozen `ingest/` files as bytes. The window
must be **closed**: the command refuses a `--to` that is not in the past, so it is not a run-now
surface. Whether a replayed result is ever promoted into `events/` is a human ruling, made after
reading the summary; nothing here assumes it.

## Modules

- **`dispersion.py`** — the §4b gap replay, in two phases.
  - `plan_symbols()` reads the frozen SEC maps and holdings for every night and returns the union of
    constituent symbols. `pull_prices()` pulls each **once**, for the first night's warm-up start
    through the last night, freezes it under the replay root and writes `pull.json`. A frozen symbol is
    never pulled again; a failed one is retried on the next invocation.
  - `compute()` is pure over frozen bytes. Per night, per basket: resolve the basket from that night's
    SEC map, take membership from that night's holdings, slice the frozen prices to the window a live
    run that night pulled, apply the R2 coverage floor, then call the **same** `dispersion.reading`,
    `schmitt.step` and `dispersion.tick_payload` the live pass calls. Schmitt state is seeded from the
    live record as of the day before `--from` and walked forward.
  - Output: `baskets/<date>/<ticker>.json` for every basket on every night (quiet ones too), and
    `summary.json` (every would-have-been spawn and revert; per basket, the replayed state on the last
    night against the live record's).

## Important to know

- **A second run is byte-identical.** Outputs are canonical JSON with no wall-clock time. Delete the
  `baskets/` folder and `summary.json` and re-run with `--no-pull` to regenerate them.
- **No look-ahead.** A night sees only price rows dated on or before it (`_Prices.window`). A test
  asserts a night sliced from the single pull equals a pull truncated at that night.
- **Two fidelity limits.** Prices pulled now are adjusted as of now. A constituent delisted or renamed
  since may not pull and is reported as a coverage gap. The second grows with time: run a replay within
  weeks of the gap.
- **It imports the runner's own helpers** (universe resolution, warm-up window, Tiingo symbol form) so
  it cannot drift from the pass it reproduces.
- **`pros backup` mirrors `replay/`**: the pulled prices cannot be re-fetched as they were.

## See also

- Spec §4b (dispersion), §7 (store tree) in `docs/spec.md`; the source-health spec, R7, in
  `docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`.
- `prospector/backtest/README.md` — the other recompute-into-a-separate-root command.
