# Decision — the dispersion gap replay is a derived record under `replay/` (source-health R7)

*2026-12-11 · Build seat · implements R7 of the source-health spec, rev 4
(`docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`), ratified by the Human
2026-12-11. Fifth of six PRs; it builds on the first (#148, the coverage floor) and the third (#150,
`dispersion.observation`).*

## The gap

From 2026-11-15 to 2026-12-10 the price source refused most constituent pulls and the dispersion pass
produced no reading for ten of eleven baskets. The frozen **holdings** and the frozen **SEC ticker map**
exist for every one of those 26 nights (the killed run of 2026-11-29 included). The constituent
**prices** do not. Nothing in the repo could turn the frozen inputs back into what the pass would have
computed, so two things stayed unknown: whether a basket fractured and recovered inside the gap, and
whether the two leads that went in active (XLI, XLU) would still be active coming out.

## What was built

- **`pros replay dispersion --from <date> --to <date> [--no-pull]`** and the package behind it,
  `prospector/replay/`.
- **Two phases, kept apart.**
  1. *Pull* (network). The union of every priceable constituent across the window is pulled **once per
     symbol**, for the range from the first night's warm-up start to the last night, and frozen under
     the replay root. A symbol that already has a frozen file is not pulled again. A symbol whose pull
     fails is recorded by failure class and retried on the next invocation.
  2. *Compute* (offline, pure). For each night and each configured basket: that night's frozen SEC map
     resolves the basket, that night's frozen holdings give the membership, the frozen prices are
     sliced to the window a live run that night would have pulled, and the **same functions the live
     pass uses** decide the outcome.
- **One file per basket per night** (`baskets/<date>/<ticker>.json`) carrying the outcome, the Schmitt
  state before and after, the edge that would have fired, the coverage achieved against the floor, the
  full tick-shaped payload, and provenance (holdings file and its SHA-256, price source, the day the
  price files were frozen, code tag, config hash).
- **`summary.json`**: every would-have-been spawn and revert; outcome counts; the per-night outcome
  map; per basket, the replayed state on the last night against the live record's; the pull result
  with failed symbols named; the fidelity limits.

## It is a second recompute-on-demand command, and why that is allowed

`CLAUDE.md` forbids run-now surfaces. `pros backtest` is the existing exception, on the ground that it
recomputes history into a separate root and never the live record. The replay is admitted on the same
ground, and each condition is a mechanism:

- **It writes only under `replay/`.** `StoreLayout` gains `kind="replay"`: a replay root must sit under
  `replay/`, a live root may not, and the three replay path builders refuse any other kind. The module
  checks the kind again on entry. Pointing a replay at the live `events/` path is impossible by
  construction, as it is for a backtest.
- **It appends no event.** The module never constructs an `EventStore`. It reads the live registry
  through a read-only connection, and the frozen `ingest/` files as bytes.
- **The window must be closed.** The command refuses a `--to` that is not before today (UTC). It cannot
  be used to recompute tonight.
- **It computes nothing the live system will read.** No sensor, fold, heartbeat or dashboard reads
  `replay/`.

`CLAUDE.md` is amended by two surgical clauses (the append-only list and the no-run-now paragraph), with
a changelog note pointing here.

## Choices made at build time

1. **One pull per symbol, sliced per night** (correction 6 to the spec, accepted by Design). For the
   2026-11 gap that is 318 pulls; one pull per symbol per night would be about 8,200. The second run
   reads the frozen bytes, which is what makes it byte-identical. The slice is the no-look-ahead
   guarantee: a night sees only rows dated on or before it. Design asked for the test, and it is there:
   a night sliced from the single pull equals a pull truncated at that night, frame for frame and then
   byte for byte in the night's output.
2. **The live pass and the replay share their arithmetic.** `dispersion.scan` was split so that the
   pure part (`reading`: newest valid z, Q, correlation matrix, baseline) and the payload builder
   (`tick_payload`) are functions both callers use. `priceable_coverage` (the R2 floor's ratio) moved
   to `ingest/holdings.py` for the same reason. The live tick payload is byte-for-byte what it was.
   The replay imports the runner's own universe resolution, warm-up window and Tiingo symbol form
   rather than copying them.
3. **Schmitt state is seeded from the live record, as of the day before `--from`, and walked forward.**
   The seed is the last trigger-relevant event with a timestamp before the first night. Events inside
   the window are never read for state. So a revert and re-spawn inside the gap is found.
4. **The R2 coverage floor applies inside the replay, and a refused night is recorded.** A basket under
   the floor is `below_coverage` with the unpriced symbols named. It is not scanned on the survivors
   and it is not silently skipped. State carries across it unchanged.
5. **Every night is visited, weekends included**, because the live runner fires every night. A weekend
   night re-reads Friday's price date, as the live pass did.
6. **The output is richer than the live record.** The live system writes a `dispersion.tick` only while
   a lead is active. The replay writes the full payload for every basket on every night, because the
   v2 layer's substrate cannot be backfilled later and here it costs nothing.
7. **Outputs carry no wall-clock time.** Canonical JSON, sorted keys. The one date that is not a
   replayed night is the day each price file was frozen, which is fixed at the freeze.
8. **`pros backup` now mirrors `replay/`.** `FOSSIL_TREES` did not include it (or `backtest/`). The
   replay's prices cannot be re-fetched as they were, so it is mirrored like `captures/`. It is not in
   the append-only set: a replay may be deleted and re-run. `backtest/` stays out, as before: it is
   regenerable from prices already frozen under `ingest/`.
9. **The registry is opened and probed before any pull.** A registry the read-only connection cannot
   read stops the command with a sentence, having spent no pulls. It never falls back to a writable
   connection on the live record. One cause was met while building: on macOS's SQLite build, a WAL
   database with no `-shm` sidecar (a registry restored from a `.backup` copy has none) refuses a
   read-only open. The production registry has its sidecar. CI's Linux build opens such a file
   anyway, so the test uses a file every build rejects.

## Fidelity limits (stated in the summary and the command's help)

- **Prices pulled now are adjusted as of now.** Returns are nearly but not provably identical to what a
  live run would have frozen that night.
- **A constituent delisted or renamed since may not pull.** It is recorded as a coverage gap on each
  night it was a member. This limit grows with time, so the replay should run within weeks of the gap.
- **It computes under today's config**, whose hash is recorded, not the config as it stood each night.

## Verification

- **Against the live pass, synthetic prices.** The test store is built by real nightly `run_tick`s. In
  the healthy scenario the replayed tick equals the `dispersion.tick` the live pass wrote that night,
  field for field; z, Q and coverage equal the night's `dispersion.observation`.
- **Against the live record, real data (read-only, a scratch copy).** The two healthy nights before the
  outage, 2026-11-13 and 2026-11-14, were replayed from the store's frozen holdings, SEC maps and the
  prices frozen on 2026-11-14. For both active leads on both nights the replayed payload is
  **identical** to the live tick: XLI z 1.559873 on 54 names, XLU z 2.611159 on 24 names. Ten baskets
  scanned; XLC returned `no_valid_z`, as it does live (`DISPERSION-XLC-NEVER-VALID-Z`). 22
  basket-nights computed in under six seconds, so the 286 of the real gap should take about 75 seconds
  after the pull.
- **Gates proven to bite.** Nine planted violations each turned a test red: look-ahead in the slice;
  the seed reading in-window events; the floor not applied; a frozen symbol re-pulled; state not
  walked forward; a replay root allowed outside `replay/`; a live layout naming a replay path; backup
  omitting `replay/`; an open window accepted.
- **Not yet done, and the real proof:** the replay of the actual gap. It needs the network and the
  owner's word.

## Running it (owner's word only)

- After R8 (#150) is live, with `--to` set to the day before R8's first live run, so the replay and the
  live observations meet without a hole.
- Away from the nightly run at 23:30 UTC: the pull shares the Tiingo budget with it.
- If the source refuses some pulls, the command reports how many failed; running it again pulls only
  those.

## Still open (Design and the Human)

- **Promoting the replay into `events/`** (spec §6) is decided after reading the summary. Nothing here
  writes to the live record or assumes that it will.
