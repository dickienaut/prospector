# Decision — say what xcorr detects: a pair coupling beyond its norm (source-health R12)

*2026-12-11 · Build seat · implements R12 of the source-health spec, rev 4 (the §6 ruling on finding F6,
ratified by the Human 2026-12-11). Sixth of six PRs; docs and copy only, independent of the other five.
The spec is committed to this repo by the first PR of the stack (#148) as
`docs/notes/2026-12-11-source-health-and-silent-degradation-spec.md`.*

## The finding (spec F6)

The Schmitt trigger enters on `z >= z_in` (`sensors/schmitt.py`), which is what spec §4a specifies
("Entry DEFAULT z ≥ 2.5"). The departure z is the pair's Fisher-z residual correlation measured against
its own trailing baseline, so a positive z is a residual correlation that has **risen** above its norm.
All 12 xcorr leads in the live record, across all 16 episodes, spawned with residual correlation above
baseline.

The top-level README described the sensor as catching "decoupling sectors" and "two sector baskets that
decouple from their trailing relationship". That is the opposite direction. A pair whose correlation
collapses produces a large negative z, and a large negative z cannot spawn a lead.

## The ruling

The docs were wrong, not the trigger. The trigger matches the spec and is left exactly as it is. The
documentation and the user-facing copy are corrected to say what the sensor does:

- it detects **sector pairs coupling beyond their norm**;
- **a collapsing correlation cannot spawn a lead**.

Whether the sensor *should* also fire on a collapse (a two-sided trigger) **stays an open v2 question**.
It is not decided here and nothing in this change moves toward it. A two-sided trigger would be a
CONTRACT change to §4a and would need its own calibration: the stress gate, `z_in`/`z_out` and the
backtest were all set for the one-sided form.

## What changed

Surgical amendments, wording only:

- `README.md` — the opening sentence and the §4a bullet.
- `prospector/sensors/README.md` — the `xcorr.py` entry gains a direction sentence.
- `prospector/dashboard/app.py` — the "Active leads" caption and the empty-state message.
- `prospector/runner/email_render.py` — the empty "Active leads" line of the email body.
- `prospector/sensors/xcorr.py` and `prospector/sensors/dispersion.py` — module docstrings (the second
  described xcorr as watching baskets "decouple").

One test is added, `tests/test_schmitt.py::test_a_large_negative_z_never_enters`, so the sentence "a
collapsing correlation cannot spawn a lead" is held true by something other than prose. It passes on
`main` today: it pins existing behaviour that the docs now rely on.

## Not changed

`docs/spec.md` §4a already states the entry rule correctly and is untouched. No threshold, sensor or
event changes. The uses of "decoupling" in `prospector/backtest/beta_diagnostic.py` describe a different
thing (a residual relationship collapsing under a faster β) and are left alone.

## Owed

The bug-register row for this (`XCORR-DOC-DIRECTION`) is opened by #148, which adds the source-health
section to `docs/bugs/INDEX.md`. This PR does not touch the register, so that it conflicts with nothing
and can merge at any time; the row is closed in the close-out change that follows the stack (the same
one that folds `docs/spec.md` to rev 19).
