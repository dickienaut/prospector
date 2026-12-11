# `prospector/runner/` — the M5 cadence driver (spec §9)

This package is the scheduled entrypoint: **one invocation = one tick**. Everything through M4 is a
pure function or a deferred pass waiting for a driver — this is that driver. It invokes the
deterministic sensors in the **CONTRACT run order**, on cadence, and renders their output. It adds
**no intelligence** (CONTRACT): all judgment lives in the sensors (as facts) and the human (as
verdicts). If a change here would make the runner *interpret* rather than *sequence*, it belongs in
a sensor or in the human's hands. **Built and live** (`pros run`).

Two invariants hold the whole package together. **Firewall (CONTRACT):** the runner touches only its
own store and its own notifier — never the detector's bucket or `portfolio.yaml`, never a trade, and
exposes **no run-now surface** (cron invokes it; scheduling is M7). **Statelessness (§9f):** it holds
nothing across ticks — every between-tick state (the launch-diff prior, each xcorr pair's Schmitt
state, the mandate prior) is recovered from the fossil record, so two cold runs over the same store
produce identical events.

## Modules

- **`runner.py`** — `run_tick(deps) -> RunLog`, the only public entry point. Executes the seven
  run-order steps (config-honesty-first → ingest → sensors §4a–§4d → identity retries → capture no-op
  → reactive snapshots → `state_changed`-pinned push) inside a `try/finally` so a fatal exception
  still writes the run-log and still pushes (the **dead-man**). Fault granularity is deliberate: a
  per-unit failure (one fund's 404, one basket's degenerate matrix) is a **soft `fault`** on `_system`
  and the tick continues; only an escaped exception is fatal. **The module docstring's state map
  (lines 15–21) is the authoritative WIRED-vs-SLOT list** — keep it current before this README.
  Currently SLOTs: **§4b dispersion + §9e shadow clock**, **§4d rebalance runner-wiring**, and the
  **§10 real email sender**. (The dispersion and rebalance *sensors* are built in `sensors/`; only
  their wiring **into the runner** is deferred — see ARCHITECTURE §9.)
- **`deps.py`** — `RunnerDeps`, the injected seam bundle for one tick: store handles, the EDGAR
  client (`persist` pre-wired to freeze-before-parse, §3), the price ingest, the notifier, the loaded
  config + its hash, the single `now`, and a `monotonic` clock (elapsed only — **never** a record
  time). `pros run` builds the live bundle; tests build a fixture one, so the whole tick runs offline
  under the network guard.
- **`notify.py`** — the notifier seam (§10). `Notifier` is the transport `Protocol`; `NullNotifier`
  is today's implementation — it records what *would* be sent and sends nothing, so the push-decision
  path is fully exercised offline. **The real SMTP/SES sender is DEFERRED** (build-order step 4). The
  runner *decides* what to send (pinned to `fold.state_changed`); the notifier is only transport.
- **`runlog.py`** — `RunLog` + `write_run_log`/`recent_runs`, the per-tick operational telemetry
  (§9g). One object per tick under `runs/{date}_{run_id}.json`, indexed in a `runs` table. It is
  **not an event on a lead** — it never folds into lead state, never drives a push, and is excluded
  from the statelessness property (run-logs differ by `run_id`/elapsed). The `runs` table is owned
  here (not in the frozen vendored `registry.py` DDL), mirroring the `resolution_queue`/`funds`
  precedent; the files are truth, the table is a disposable index.

## Important to know

- **The four subtle bits (§9, marked inline in `runner.py`):** (1) config-hash **before** any sensor
  — acting on an un-fossilized config change is a hindsight hole; (2) the mandate prior comes from the
  last **frozen** prospectus blob, never the registry `prospectus_accession` an intra-run identity
  pass may advance (§9c); (3) deferred passes are **called with** their sectors, never assume them
  (§9d); (4) the shadow clock surfaces readiness, **never** auto-promotes (§9e).
- **Push cadence is mechanical, not editorial:** `_compute_push` fires iff some lead's
  `{status, shadow, verdict}` changed, or any fault occurred. Ticks, silent corroborations
  (rebalance / `mandate.changed` / launch accretion), and queue mechanics produce no such delta and
  so do not push — this is the anti-slot-machine cadence, enforced in code.
- **The xcorr bridge:** universe tickers resolve to series-ids from **this tick's mf map**
  (`_universe_series_ids`), **not** the registry — the seed universe is never "launched" and so is
  never registered; reading the registry would leave xcorr permanently inert.
- **Source health (2026-12-11 — a sensor going quiet for plumbing reasons must page).** Four things a
  pass may no longer do silently. A configured sector the SEC map cannot key raises
  `universe.unresolved:{ticker}` and both sensor passes read `degraded` (`_check_universe_resolution`).
  The constituent-pull tally the per-name tolerance used to discard is aggregated, and a **source-level**
  pattern (any 429, any 401/403, a systemic share of the rest) raises ONE `prices.source:{source}:…`
  fault per class (`_emit_price_source_faults`) — a lone 404 stays a silent coverage gap. A basket whose
  priced weight is under `dispersion.min_priced_coverage` of its priceable weight is **not scanned**
  and raises `dispersion.coverage:{ticker}`. And `runlog.dispersion_baskets` records every basket's
  outcome: `sensors["dispersion"]` is `"ran"` only when ALL of them were scanned, else `"degraded"`.
  Every key is stable (no URL, count or date), so each pages once and then rides the heartbeat. See
  `docs/decisions/2026-12-11-source-health-price-fault-and-coverage-floor.md`.
- **Stale active leads (2026-12-11, source-health R4).** After every sensor pass, `_check_stale_leads`
  faults each `active` lead (shadow included) whose newest tick-class event (`xcorr.tick`,
  `xcorr.departure`, `dispersion.tick`) is more than `schedule.stale_lead_days` UTC calendar days old:
  `lead.stale:{lead}`, `operational`, so it pages once and then rides the heartbeat. It is a fault about
  the RUNNER, not a lead state change — no lead event is written and the fold gains no clock, so the
  §4b "shadow never pages" CONTRACT is untouched. **xcorr leads are skipped on a run the stress gate
  froze** (`runlog.xcorr_stress_frozen`): an active pair emits nothing by CONTRACT there. A run where
  xcorr was skipped or faulted is not exempt. See `docs/decisions/2026-12-11-stale-active-lead-fault.md`.
- **Every scanned basket leaves a record (2026-12-11, source-health R8).** After a basket is scanned,
  `_record_dispersion_observation` appends one compact `dispersion.observation` to `_system` — quiet or
  active — guarded on `(series_id, as_of)`, so a same-day re-run or a weekend run (the price date has
  not moved) writes nothing. A record, not a signal: no lead state, no trigger type, no page. See
  `docs/decisions/2026-12-11-dispersion-observation-every-scanned-basket.md`.
- **The heartbeat reports the week (2026-12-11, source-health R5/R6/R10/R11).** `_email_context` loads
  every run-log since the previous heartbeat (`runlog.run_logs_since`, plus this run, whose log is not
  yet written) and `views.source_health` folds them: nights completed against nights expected (a night
  with events but no run-log is a run that died), baskets scanned, constituent pulls, stale leads, and
  every page-worthy fault key in the window. **Health is DEGRADED on any of those**, not just on the
  sending run's faults. `views.lead_changes_since` adds a spawn/revert digest that includes shadow
  leads (a digest, never a page). The body's fault list is split by category BEFORE it is limited, and
  `heartbeat_is_due` counts **UTC calendar days** — `timedelta.days >= 7` fired every 8 days. See
  `docs/decisions/2026-12-11-heartbeat-source-health-and-weekly-cadence.md`.

## See also

- Spec **§9/§9a–§9g** and §10 in `docs/spec.md`; `ARCHITECTURE.md`
  §2/§9. Decisions: `docs/decisions/2026-07-06-m5-runner-skeleton.md`, `-mandate-9c.md`,
  `-soi-corroboration-retry-9d.md`, `-soi-fetch.md`, `-prices-ingest-and-p1.md`,
  `2026-07-07-xcorr-live.md`, `2026-07-07-tiingo-price-source.md`, `2026-07-08-live-cadence-qa-fixes.md`.
