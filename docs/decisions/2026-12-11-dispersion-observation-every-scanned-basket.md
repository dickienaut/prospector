# Decision — every scanned basket leaves a `dispersion.observation` (source-health R8)

*2026-12-11 · Build seat · implements R8 of the source-health spec, rev 4
(`docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`), ratified by the Human
2026-12-11. Third of six PRs; it builds on the first (#148), which supplies the per-basket outcome.*

## The gap

The live system writes a `dispersion.tick` only while a lead is active. A basket that is not an active
lead leaves **no dispersion record at all**: nine of eleven baskets normally have no daily history. When
the 2026-11 blackout ended, the only way to learn what those baskets did was to re-pull prices and
replay them (R7), and re-pulled prices are adjusted as of today, not as of then. Every night without a
record makes that replay longer and less faithful, which is why this PR was moved ahead of the heartbeat
work.

## What was built

- **A new event type, `dispersion.observation`**, appended to the **`_system`** lead: one per scanned
  basket per price date, whether the basket is quiet or active.
- **The payload is compact by design** (`dispersion_observation_payload`): `series_id`, `ticker`,
  `as_of`, `q`, `q_baseline_mean`, `q_baseline_std`, `z`, `n_constituents`, `coverage_actual`, `state`
  (`quiet` | `active`, the Schmitt state after the run). No membership, no clusters, no correlation
  structure. The generous `dispersion.tick` on an active lead is **unchanged** and stays the substrate
  for the v2 layer (§4b CONTRACT).
- **`dispersion.scan`'s return is extended** with `n_matrix`, `q_baseline` and `state`. The correlation
  matrix and the Q baseline at `as_of` used to be computed only inside the tick builder, so a quiet
  basket never had them. They are now computed once and read by both the tick and the observation, so
  the two records of one reading cannot disagree. The tick payload is byte-for-byte what it was.
- **`dispersion.observation` joins `V1_TYPES`** (`fold/fold.py`), so nothing folding `_system` counts it
  as an unknown type.

## It is a record, not a signal

- It lives on `_system`, so it can never be read as lead state. The fold of a lead never sees it.
- It is not in `_DISPERSION_TRIGGER_TYPES`: it cannot reconstruct, enter or exit a Schmitt state.
- It changes no lead's `{status, shadow, verdict}` and raises no fault, so `_compute_push` is unaffected.
  It never pages.
- Nothing in v1 reads it. It is a write-ahead for R7's comparison and for any later question of the form
  "what was this basket doing on that date".

## Choices made at build time

1. **The guard is R8's own, and it is keyed on the price date.** The tick path has no idempotency guard
   to reuse: event ids are `uuid4`, and a same-day re-run double-writes ticks today (8 dates since July
   have two runs). So the observation carries a narrow guard of its own: skip when one already exists
   for `(series_id, as_of)`, read from the record at the start of the pass. **A consequence, and a
   correct one:** weekend and holiday runs write none, because `as_of` has not moved and there is no new
   reading. Volume is about eleven events per trading day, roughly 2,800 a year.
2. **`n_constituents` is the matrix size.** `scan` used to return only `len(membership.members)`, the
   priceable-member count. When one name fails to price, the matrix is one narrower than the membership.
   The observation carries the number the Q was actually computed on, the same number the tick carries.
3. **Only a scanned basket writes one.** A basket the coverage floor refused (R2), or one with no valid
   z, writes nothing; the run-log's per-basket entry (R3) is the record of why. So XLC, which has never
   produced a valid z (`DISPERSION-XLC-NEVER-VALID-Z`), writes no observations either.
4. **A failed write is a soft fault and changes nothing else.** It is recorded after the basket's
   outcome, in its own boundary, with the key `dispersion.observation:{ticker}`. A basket that was
   scanned stays `scanned`. The key is not marked as recorded, so the next run tries again.
5. **The existing `n_constituents` key on `scan`'s return is kept** with its old meaning, so no existing
   caller or test changes. The matrix size is the new `n_matrix`.

## Evidence

- `tests/test_runner_dispersion_observation.py`, 9 tests. Three planted violations each turn it red: the
  guard removed (2 fail), the priceable count used for `n_constituents` (1 fails), the type left out of
  `V1_TYPES` (1 fails).
- One test asserts the observation's `q`, `z`, baseline mean, baseline std and matrix size **equal the
  generous tick's** on a basket that spawns.
- **Real substrate** (slow, needs `PROSPECTOR_REAL_STORE`): the patched pass over the frozen inputs of
  2026-11-14 writes ten observations, one per scanned basket and none for XLC; over 2026-11-15 it writes
  exactly one, for XLK.
- Full suite green, including every existing dispersion payload test.

## Owed

- The spec §5 event table gains a `dispersion.observation` row in the single `docs/spec.md` fold
  (rev 19) after the stack lands, as recorded in
  `2026-12-11-source-health-price-fault-and-coverage-floor.md`.
- R7 (the gap replay) sets `--to` to the day before this change's first live run.
