# Decision — a stale active lead is a plumbing fault, and it pages (source-health R4)

*2026-12-11 · Build seat · implements R4 of the source-health spec, rev 4
(`docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`, committed by the first PR of the
stack, #148), ratified by the Human 2026-12-11. Second of six PRs.*

## The finding (spec F4)

`disp-eb33f8be24` (XLI) and `disp-5e7b57a23e` (XLU) sat `active` with a last tick of 2026-11-14 for four
weeks. The fold is a pure function of events with no clock, correctly, and no other layer looked for an
active lead that had stopped ticking. `pros lead list` showed both as active on a z that was 26 days old
and gave no sign of age.

## The ruling this records (Design, ratified by the Human)

§4b says a shadow lead never pages. A stale-lead fault **is not a lead state change**: no lead event is
written, the fold does not move, the lead's status, shadow flag and verdict are untouched. It is a fault
about the *runner* — a sensor stopped reaching a lead it is supposed to tick every night — so it belongs
to §10's `operational` category and pages, for a shadow lead as for a live one. **§4b is untouched.** The
shadow→paging promotion stays a human config flip; nothing here promotes, demotes or re-trusts a shadow
lead.

## What was built

- **`_check_stale_leads`** (`prospector/runner/runner.py`), run in `_run_sensors` after every sensor pass
  and before the identity retries, in its own fault boundary. For each lead whose folded status is
  `active` (shadow included) it takes the newest tick-class event — `xcorr.tick`, `xcorr.departure`,
  `dispersion.tick` — and, if that is more than `schedule.stale_lead_days` (DEFAULT 3) days old, emits one
  `operational` fault, subsystem `lead.stale`, key `lead.stale:{lead}`, `lead=` set. The key carries no
  date or count, so the fault pages once and then rides the heartbeat while the lead stays stale. The
  lead ids found are also written to `runlog.stale_leads` for the heartbeat's source-health block (R5).
- **The read lives in `prospector/dashboard/views.py`** (`TICK_CLASS_TYPES`, `last_tick_ts`,
  `last_tick_by_lead`, `stale_active_leads`), beside the fold and not inside it. The runner, the CLI and
  the dashboard share it.
- **`xcorr.scan` returns `stress_frozen`** in its summary; `_run_xcorr` carries it on the run-log
  (`xcorr_stress_frozen`).
- **Age is visible at the read surface**: `pros lead list` gains a trailing `last_tick` date column; the
  dashboard's active-leads and dispersion-shadow tables and the board snapshot's two lead tables gain a
  `last_tick` column.

## Choices made at build time

1. **The stress-gate exemption (rev 4, Build correction 1).** On a day the stress gate is frozen,
   `xcorr.scan` emits nothing for an already-active pair, by CONTRACT (§4a). Without an exemption every
   live xcorr lead would raise `lead.stale` after three stressed days and the system would read degraded
   during a market crisis with nothing broken. So on a run where `stress_frozen` is true, xcorr leads are
   skipped by the check. The first unfrozen run ticks them again *before* the check runs, so the thaw
   raises nothing either. Dispersion leads are never exempt (the gate does not apply to them). A run
   where xcorr was **skipped** (no price panel) or **faulted** is not exempt: that silence is plumbing,
   which is what the check exists to find.
2. **Age is counted in UTC calendar days, strictly greater than the limit.** A tick dated three calendar
   days before tonight's run is not stale; four is. Counting elapsed 24-hour periods instead would make
   the answer depend on which second the run starts: the nightly run begins a second or so earlier or
   later each night, and that exact jitter is why the weekly heartbeat has gone out every eight days
   since 2026-11-07 (R11). With the default of 3 the fault fires on the **fourth** night without a tick.
3. **A lead with no tick-class event is aged from its spawn**; one with neither is skipped. Both spawners
   write a tick-class event with the spawn, so in practice the fallback only matters for hand-seeded
   leads. A lead whose age cannot be attributed is not reported with a guessed one.
4. **Accretions do not count as ticks.** A `rebalance`, a `mandate.changed` or a corroboration landing on
   a lead says nothing about whether its own sensor still reaches it, so `TICK_CLASS_TYPES` is exactly
   the three types the spec names.
5. **`lead.spawned` and `*.reverted` are not tick-class.** A reverted lead is not `active` and is never
   checked; a re-spawned one gets a fresh tick-class event with the spawn.

## Evidence

- `tests/test_runner_stale_leads.py`, 11 tests. Three planted violations each turn it red: the exemption
  removed (1 test fails), the check not called (3 fail), ages counted in elapsed time (5 fail).
- The spec's acceptance test: a shadow lead four days stale raises the fault and pushes; the next night
  (five days, the message has moved, the key has not) does not push again; the lead has no new events and
  its fold is byte-identical.
- **Real substrate, read-only.** Over a copy of the live registry, the check was evaluated on every
  night from 2026-07-10 to 2026-12-10 seeing only the events that existed by then. It names exactly two
  leads, `disp-5e7b57a23e` (XLU) and `disp-eb33f8be24` (XLI), first on 2026-11-18 (the fourth night of
  the blackout) and on every night after. No xcorr lead and no other date is ever named: **no false
  positive in 154 nights**, including every weekend.

## What this does not do

- It does not see **stale prices** (a source that answers 200 with data that stopped advancing): both
  sensors keep ticking with a fresh `ts`. That is Build gap C, parked for Design in spec §7.
- Nothing renders `runlog.stale_leads` yet; the heartbeat block is R5 (the fourth PR).
- `docs/spec.md` is not amended here. One fold (rev 19) is owed after the stack lands, as recorded in
  `2026-12-11-source-health-price-fault-and-coverage-floor.md`.
