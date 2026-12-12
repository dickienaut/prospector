# Decision — the heartbeat reports the week, not the night, and it is weekly (source-health R5, R6, R10, R11)

*2026-12-11 · Build seat · implements R5, R6, R10 and R11 of the source-health spec, rev 4
(`docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`), ratified by the Human
2026-12-11. Fourth of six PRs. It reads what the first (#148) and second (#149) write, so its branch
carries both.*

## The finding (spec F5, and Build gaps A and B)

Four heartbeats went out during the 2026-11 blackout (11-15, 11-23, 12-01, 12-09) and every one read
OK. Three separate things made that possible, and a fourth made the dead-man itself late:

1. **Health was read from the sending run alone.** A fault that paged on Tuesday was followed by an OK
   heartbeat on Sunday.
2. **The body's fault list could be crowded out.** `build_context` took the 20 newest faults and split
   them by category afterwards. Each run writes 19 to 23 review-advisories on one timestamp, so the 20
   newest were always one run's advisories and an operational fault from any earlier run never appeared.
3. **Nothing compared runs completed against runs expected.** The 2026-11-29 tick wrote 17 faults and 4
   ticks and died before its `finally` wrote the run-log. It left events and no run record, and nothing
   reported it.
4. **The weekly heartbeat went out every 8 days.** `heartbeat_is_due` tested `timedelta.days >= 7`. The
   seventh night's run starts a second or so before the previous send's timestamp (23:30:05 against
   23:30:06), so it read 6 and waited another night. Every interval from 2026-11-07 was 8 days, against
   the dead-man's own rule that silence beyond 7 days means broken.

## What was built

**R5 — a source-health block, and Health over the window.** `views.source_health` reads every run-log
written since the previous heartbeat (`runlog.run_logs_since`, from the run-log FILES, with the sending
run appended) and the dates that carry events (`runlog.event_dates_since`). The email body gains a block:

- nights completed against nights expected, naming any night with **events but no run record** (a run
  that started and died) and any night with neither;
- every sensor's status for the sending run, verbatim;
- dispersion baskets scanned out of resolvable, naming each basket that was not scanned and why;
- constituent price pulls succeeded out of attempted;
- stale active leads by name;
- every distinct page-worthy fault in the window, with the number of runs it appeared in and its dates.

The **Health** line is DEGRADED if any page-worthy fault fired in any run of the window, and it names the
fault keys.

**R6 — lead changes since the last heartbeat.** `views.lead_changes_since` lists every lead that spawned
or reverted since the previous heartbeat, **shadow leads included**, with its current status and latest
z. A shadow dispersion change still never pushes (§4b CONTRACT, untouched): this is a digest on the
existing weekly cadence, not a new page.

**R10 — partition before limiting.** `views.fault_log_by_category` splits the fault log by §10 category
first and limits each side to 20. The operational list can no longer be crowded out.

**R11 — calendar days.** `heartbeat_is_due` counts UTC calendar days between the last send and now. The
dead-man view (`views.heartbeat`) counts its silence on the same clock, so a weekly send reads "7d ago,
on cadence" and not "6d ago".

## Choices made at build time

1. **A night without a completed run also reads DEGRADED.** The ratified text keys Health on page-worthy
   faults. A heartbeat that says "Health: OK" one line above "7 of 8 nights completed" is the
   count-honesty failure this repo already names (the summary must match what the body shows), so a
   shortfall degrades Health too. *This goes one step past the spec's wording; Design should confirm it.*
2. **Nights, not runs.** One run is expected per UTC calendar night. Two runs on one night count as one
   night completed, and the block reports the night count. The window is every night after the previous
   heartbeat's date, through tonight.
3. **Faults are named by their stable key**, the same identity nuisance-suppression uses, falling back to
   the subsystem. The Health line names at most six and says how many more; the block lists all of them.
4. **Sensor statuses are shown verbatim.** The renderer does not map a status to healthy or unhealthy,
   so a literal it has not met (R3 added `degraded`) cannot be displayed as fine.
5. **A field an old run-log does not carry renders as "not recorded".** Run-logs written before R1, R3
   and R4 have no per-basket map, pull counts or stale list. Absent is not healthy.
6. **The same block rides a push email.** Push and heartbeat share one body, so a fault push also shows
   the week so far.
7. **A window read that fails drops the block, not the email.** It raises `notify.source_health` and the
   Health line falls back to the sending run's faults.

## The edge Design asked to see (R11)

A send delayed past midnight UTC is dated the next day, so the following heartbeat is anchored one night
later. Example, pinned by `test_edge_a_send_delayed_past_midnight_utc_anchors_the_next_one_a_night_later`:
the heartbeat due on the night of 2026-11-14 goes out at 00:10 UTC on the 15th. On the 21st at 23:30 the
gate reads six calendar days and does not send; it sends on the 22nd. That is 7 days 23 hours 20 minutes
after the late send, and eight nights after the slot the late one missed. Each interval is still at most
one night over the cadence, and the anchor does not drift back by itself. **Not fixed**, as asked: a fix
needs an anchor that is independent of when the send happened (a fixed weekday, or the scheduled slot),
which is a design choice. This test also passes on the old code, since it pins behaviour and does not
change it.

## Evidence

- `tests/test_heartbeat_source_health.py`, 14 tests. 13 fail against the code before this change; the
  fourteenth is the edge-case pin above.
- The spec's two tests: a page-worthy fault three runs ago and not since reads DEGRADED and names the
  key; a window with one missing night shows the shortfall.
- R10: one operational fault three runs back, 23 advisories a run since, is the one line in the
  operational list.
- R11: last send 23:30:06, run seven nights later at 23:30:05, is due; six nights later is not.
- **Real substrate, read-only.** Over a copy of the live registry and run-logs, the block was rendered
  for the last three heartbeat windows. For the window ending 2026-12-01 it reads "7 of 8 nights
  completed — NO RUN RECORD for 2026-11-29 though events were written" and Health DEGRADED; the other two
  windows read 8 of 8. Those old run-logs carry no price fault (none was ever raised, which is the
  defect #148 fixes), so the fault list is empty and the basket, pull and stale lines read "not recorded".

## What this does not do

- It does not find out **why** the 2026-11-29 run died. It makes such a run visible within a week.
- A killed run that is followed by a successful re-run on the same night is not detected (detection is
  by date).
- The dashboard does not show the block; it is in the email only.
- `docs/spec.md` is not amended here; the single fold (rev 19) is owed after the stack lands.
