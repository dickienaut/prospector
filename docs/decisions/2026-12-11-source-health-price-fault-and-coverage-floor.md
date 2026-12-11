# Source health, part 1 — the source-level price fault, the coverage floor, the truthful run log, and the unresolved-ETF fault (R1, R2, R3, R9)

**Date:** 2026-12-11
**Status:** ratified. Design specified R1–R12 in `docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`
(rev 4); the owner ratified them the same day. Build seat implemented R1, R2, R3 and R9 here. This record holds
the build-time choices the spec left to Build, with their evidence.
**Touches:** `runner/runner.py` (`_build_constituent_panel`, `_run_dispersion`, `_run_xcorr`, `_run_sensors`,
`_build_sector_panel`, new `_universe_resolution`, `_check_universe_resolution`, `_emit_price_source_faults`,
`_emit_coverage_fault`), `runner/runlog.py` (`RunLog.dispersion_baskets`, `RunLog.price_pulls`),
`config/prospector.yaml` (two new DEFAULTs).
**Builds on:** `2026-07-10-10-email-sender.md` (the §10 fault taxonomy and stable-key suppression),
`2026-07-09-dispersion-vertical-9e.md`, `2026-07-10-9e-constituent-symbol-resolution.md`.

## The finding

On 2026-11-15 the Tiingo subscription lapsed to the free tier (50 requests an hour). From that run until
2026-12-10 — 25 completed runs and one killed run — the dispersion pass priced 38 constituents a night instead
of 305. Ten of eleven baskets went dark, XLC was left with a handful of names, two active dispersion leads
stopped ticking, and the system reported itself healthy: no fault, no page, `sensors["dispersion"] == "ran"`,
four weekly heartbeats reading OK. The owner found it four weeks later by reading the store.

The refusal was swallowed at four points, each individually reasonable: `_fetch_with_retry` fails fast on a
429 from an hourly-capped source; `_build_constituent_panel` tolerated every per-constituent failure with
`except Exception: continue`; `_run_dispersion` skipped a basket with no prices without a word; and `ran_any`
was set by any single basket that reached `scan`. `_run_dispersion`'s own docstring promised "never a silent
no-op". The invariant lived in prose only (bug class 3), and the failure was silent (class 8).

## What was built

- **R1 — one source-level fault per failure class.** `_build_constituent_panel` keeps its per-constituent
  tolerance and now returns `(panel, tally)`. `_run_dispersion` aggregates the tally across baskets and, after
  the loop, `_emit_price_source_faults` raises at most one `operational` fault per class on a stable key:
  `prices.source:{source}:429`, `prices.source:{source}:unauthorised`, `prices.source:{source}:systemic`.
- **R2 — a coverage floor in front of `scan`.** Priced weight over priceable weight must reach
  `dispersion.min_priced_coverage`, or the basket is not scanned (no tick, no spawn, no revert) and raises
  `dispersion.coverage:{ticker}`.
- **R3 — the run log tells the truth per basket.** `runlog.dispersion_baskets` maps each configured basket to
  `scanned`, `no_valid_z`, `below_coverage`, `no_prices`, `not_priceable`, `fault` or `unresolved`.
  `sensors["dispersion"]` is `ran` only when every entry is `scanned` or `no_valid_z`; otherwise `degraded`.
- **R9 — an unresolved sector ETF pages.** `_check_universe_resolution` runs before the xcorr pass and raises
  `universe.unresolved:{ticker}` for each configured sector the SEC map cannot key, and both sensor passes
  report `degraded`.

## Build-time choices

### 1. The floor is 0.90, and here is the measurement

The spec asked Build to measure the achieved ratio over the frozen healthy history before choosing. Method:
for every basket on every date from 2026-07-10 to 2026-11-14, re-parse the frozen holdings file, apply the same
weight-covering and priceable-member filters the runner uses, and count a constituent as priced when its
frozen Tiingo file exists for that date. 1,408 basket-dates.

| | basket-dates | ratio |
|---|---|---|
| Healthy history, 2026-07-10 to 2026-11-14 | 1,407 of 1,408 | 1.0000 |
| The one exception | XLRE, 2026-08-18 (21 of 22 names) | 0.9478 |
| Outage, 2026-11-15 to 2026-12-10, XLK | 26 of 26 | 1.0000 |
| Outage, XLC | 26 of 26 | 0.4876 to 0.5685 |
| Outage, the other nine baskets | 234 of 234 | 0.0000 |

The spec's rule was "just under the observed minimum for healthy runs; if that minimum is above 0.95, propose
0.90". The observed minimum is 0.9478, a hair under 0.95, so the letter of the rule would put the floor near
0.94. Build chose **0.90** anyway: a floor 0.008 under a single observation would trip on the next
slightly-heavier single miss, which is the lone-404 coverage gap the design explicitly keeps silent. 0.90
tolerates one mid-weight name, and the two populations it separates are nowhere near it (0.9478 and above
against 0.5685 and below). It is a DEFAULT; moving it leaves a `config.changed` fossil.

The denominator is the **priceable** weight, not total basket weight. Foreign, cash and placeholder lines are
excluded before the pull by design (`priceable_members`), and that excluded weight is a known, stable gap that
is not the source's doing. `coverage_actual` on the tick payload is unchanged and still reports priced weight
over total basket weight.

### 2. `systemic` is the residual class

The spec defines systemic as "failed pulls exceed `prices.systemic_failure_share` of attempted pulls". Built
literally, a rate-limited run raises two faults for one cause: the 429 fault and a systemic fault restating
it. Build made systemic the **residual**: it counts the failures the other two classes do not explain (404s,
transport errors, parse errors, empty frames). No page is lost by this. Any 429 pages under its own key, any
401 or 403 pages under its own key, and a run with neither still pages when the rest exceed the share.

### 3. A basket with no prices, or with nothing priceable, also raises the coverage fault

The spec's R2 text covers a basket under the floor; R3 lists `no_prices` and `not_priceable` as run-log
statuses only. A basket whose every pull 404s, in a run where that is under the systemic share (one basket of
eleven is about 9% of pulls), would then be dark with no page — the failure this work exists to end. Both are
the zero-coverage case of R2 and raise `dispersion.coverage:{ticker}` with `coverage_achieved: 0.0`.

### 4. The first-refusal count spans the whole run

The message reports how many requests the source served before its first refusal ("first refusal after 50
requests this run (12 sector + 38 constituent)"). That number is what identifies a plan-tier cap at a glance,
and it has to include the sector-panel pulls that precede the constituent pulls, so `_build_sector_panel`
records its attempt count in `runlog.price_pulls["sector"]`. The count rides the message, never the key.

### 5. `degraded` on xcorr too

R9 marks `sensors["xcorr"]` `degraded` when a configured sector is unresolved, because the scan skips every
pair containing it. Nothing in the tree reads `runlog.sensors` today (no email, dashboard or export consumer),
so the new literal has no consumer to break. The heartbeat block that surfaces it is R5, in a later PR.

### 6. The test harnesses stopped relying on the silent drop

Thirty-three existing tests across nine files ran the default eleven-sector universe against an SEC map
holding one or two rows, and relied on the other sectors vanishing without comment. Under R9 each of those
runs raises and pages. Left alone, every "nothing pushed" assertion would fail and every "it pushed"
assertion would pass for the wrong reason (`test_persistent_price_fault_pages_once_over_real_ticks` did).
The harnesses now serve a map that resolves the universe they configure, either by adding declared-synthetic
rows for the remaining sectors or by narrowing the universe explicitly. A throwaway audit, not committed,
confirmed that no test outside `test_runner_source_health.py` raises the R9 fault.

## Evidence the gate bites

All ten tests in `tests/test_runner_source_health.py` fail against the production code of `origin/main`
`9e0817a` (run with this branch's tests over main's `prospector/` and `config/`). Seven fail on behaviour: no
fault is raised, the pass reads `ran`, the four-name basket spawns. Three are protective tests (the lone 404,
the unwarmed basket, the failed map load) whose behaviour main already has; they fail there only because the
run-log fields they read do not exist yet. The four-name-basket test
carries its own control: the same inputs with the floor set to 0.0 do spawn a lead. The real-substrate test
(`-m slow`, needs `PROSPECTOR_REAL_STORE`) replays the pass over the frozen inputs of 2026-11-14 and 2026-11-15:
the first is `ran` with 305 of 305 pulls landing; the second is `degraded` with `prices.source:tiingo:429`
("refused 267 of 305"), XLK `scanned`, XLC `below_coverage` at 56.8%, and the other nine `no_prices`.

## Found on the way, not fixed here

- **XLC has never produced a dispersion z.** On the healthy night of 2026-11-14 the real-substrate replay
  records XLC as `no_valid_z`, and the same holds on every sampled date back to 2026-07-10. Its spectral
  bipartition is degenerate (Q is NaN) on 20 to 74 days of each trailing window, and the Q baseline requires
  252 unbroken days, so the z is never defined. The XLC dispersion lead has no event of any kind in the live
  record. This predates the outage and is unrelated to it; R3 is what made it visible. The spec's F3 says the
  four-name XLC basket "did not" spawn in the outage window; it could not have. The remedy is sensor
  mathematics (how a degenerate split or a NaN in the baseline is treated), which is a §4b calibration
  question for Design, so it is registered open (`DISPERSION-XLC-NEVER-VALID-Z`) and not touched.
- Under the ratified R3, `no_valid_z` counts as healthy. For a basket that is unwarmed for a few days that is
  right. For one that has been `no_valid_z` for five months it is not, and nothing yet distinguishes the two.

## Owed

- `docs/spec.md` is not amended in this PR. Its §4b text already says `dispersion.weight_coverage` "is the
  floor below which the tick is not trusted"; this PR is the first code that enforces a floor. The fold of
  R1–R12 into the build spec is one rev (rev 19) after the six-PR stack lands, not six header edits that
  would collide across stacked branches.
- Acceptance on the live system is the owner's, per the spec's §8.
