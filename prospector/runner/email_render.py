"""Email rendering — deterministic templating of folds into (subject, body) (spec §8a, §10).

The sender is a **dumb templater**: this module turns a `context` dict (folds the runner gathered) into
the heartbeat / state-change / fault emails §8a specifies. It is a **pure function of the folds** — no
LLM, no generated prose (CLAUDE.md "no LLM text as data"): the same context renders the same bytes, so
the email is honest by construction and unit-testable with no socket/browser (same discipline as
`dashboard/export.py`). It reuses the SAME `dashboard/views.*` view-models the board-snapshot export and
the dashboard render — share shapes, never a second copy that can drift.

Boundary (build note 2026-07-10-10): this module renders; it never DECIDES to send. The push decision
(the shadow-push gate + the nuisance-alarm suppression) lives in the runner's `_compute_push`. `build_context`
gathers folds; `render_push` / `render_heartbeat` template them. Neither reads a threshold or re-runs a sensor.
"""

from __future__ import annotations

from typing import Iterable

from prospector.dashboard import views
from prospector.runner.fault_taxonomy import page_worthy_faults  # PAGE-WORTHY-MIRROR: the ONE §10 predicate,
# shared with runner._compute_push so the email subject and the push decision cannot diverge (class 3).


# --- small render helpers (self-contained, mirroring export._fmt so this stays a standalone pure module) ---

def _fmt(v) -> str:
    """A value as compact display text: None -> em-dash, float -> 4 sig figs, else str."""
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def _age(days: int | None) -> str:
    return "—" if days is None else f"{days}d"


# --- the context (the folds the renderers template — gathered once, in the runner) ----------------

def build_context(registry, states: Iterable[dict], runs, machine, cfg: dict, now: str, *,
                  faults: list, changed_leads: dict, trigger: str,
                  source_health: dict | None = None) -> dict:
    """Gather every fold the §8a email templates need, ONCE, into a plain dict. Pure over the stored
    record (calls only `views.*` — no fetch, no recompute, no write). `states` is `views.fold_all_leads`,
    `runs` is `recent_runs` (newest first), `machine` is the read-only ResolutionMachine (manual queue).
    `faults` is THIS tick's fault list (the push subject keys on it); `recent_faults` is the forensic log
    the body shows (so a persisting fault stays visible in the heartbeat even when suppressed from paging).
    `source_health` is `views.source_health` over the run-logs since the previous heartbeat (R5) — the
    runner gathers it, since it alone holds the sending run's not-yet-written log; None omits the block
    and leaves the Health line on this run's faults (the pre-R5 behaviour, kept for callers without it)."""
    states = list(states)
    ceiling = int((cfg.get("oracle") or {}).get("active_lead_ceiling", 8))
    shadow_days = int((cfg.get("dispersion") or {}).get("shadow_days", 90))

    ranked = views.rank_active_leads(states)
    active = [{"lead": s["lead"], "display": s.get("display"), "spawner": s.get("spawner"),
               "latest_z": s.get("latest_z"), "verdict": s.get("verdict"),
               "spawned_at": s.get("spawned_at"), "event_count": s.get("event_count"),
               "age_days": views._days_between(s.get("spawned_at"), now)} for s in ranked]
    shadow = views.shadow_panel(states, now, shadow_days)
    cs = views.ceiling_status(states, ceiling)
    last_sent = views.last_heartbeat_sent(registry)      # M7-01: the last HEARTBEAT sent (not the last run)
    cadence = int((cfg.get("schedule") or {}).get("heartbeat_cadence_days", 7))
    hb = views.heartbeat(runs, now, last_sent, floor_days=cadence)  # PRIOR send — the tick records after
    queue = views.manual_queue(machine) if machine is not None else []
    health = views.registry_health(states)
    # R10: partition by category BEFORE limiting. `fault_log(limit=20)` then a split let one run's ~20
    # advisories (all on one `ts`) fill the window, so an operational fault from any earlier run never
    # reached the body — and R5's Health line could name a fault the list below it did not show.
    op_recent, adv_recent = views.fault_log_by_category(registry, limit=20)
    # R6: every lead that spawned or reverted since the previous heartbeat, shadow included.
    lead_changes = views.lead_changes_since(registry, last_sent)

    return {
        "now": now,
        "trigger": trigger,                       # "push" | "heartbeat" (which subject to build)
        "active": active,                         # ranked live (non-shadow, non-macro) leads, with age
        "shadow": shadow,                         # dispersion burn-in rows (elapsed/target/complete)
        "ceiling": cs,                            # {count, ceiling, over, banner}
        "heartbeat": hb,                          # the dead-man dict {ok, reason, last_run_date, ...}
        "queue": queue,                           # manual-resolution queue (rendered only when non-empty)
        "faults": list(faults or []),             # THIS tick's faults — the FAULT subject/emphasis
        "recent_faults": op_recent + adv_recent,  # forensic body section: 20 newest of EACH category (R10)
        "source_health": source_health,           # R5: the window since the previous heartbeat (or None)
        "lead_changes": lead_changes,             # R6: spawned/reverted since then, shadow included
        "last_heartbeat": last_sent,              # the previous heartbeat's ts (None on the first)
        "changed_leads": dict(changed_leads or {}),            # lead -> [changed {status,shadow,verdict}]
        "health": health,
    }


# --- source health (R5): the window since the previous heartbeat ----------------------------------

_MAX_NAMED = 6   # fault keys named on the one-line Health summary; the block below lists every one


def _nights(n: int) -> str:
    return f"{n} night" if n == 1 else f"{n} nights"


def _window_health(sh: dict) -> str:
    """The Health verdict over the WINDOW since the previous heartbeat. DEGRADED when any page-worthy
    fault fired in any run of the window (it names the keys), or when a night in the window has no
    completed run (a run that never started, or one that died before writing its log). OK only when
    neither is true — a heartbeat must never say OK above a body that shows otherwise."""
    reasons = []
    pw = sh["page_worthy"]
    if pw:
        names = ", ".join(f["label"] for f in pw[:_MAX_NAMED])
        more = f" (+{len(pw) - _MAX_NAMED} more)" if len(pw) > _MAX_NAMED else ""
        reasons.append(f"{len(pw)} page-worthy fault(s) since the last heartbeat: {names}{more}")
    short = len(sh["nights_killed"]) + len(sh["nights_missing"])
    if short:
        reasons.append(f"{_nights(short)} without a completed run")
    return "OK" if not reasons else "DEGRADED — " + "; ".join(reasons)


def _source_health_lines(sh: dict) -> list[str]:
    since = (sh.get("since") or "")[:10]
    head = f"Source health since the last heartbeat ({since}):" if since else \
        "Source health (no heartbeat sent before this one — every run on record):"
    lines = [head]

    runs = (f"  · Runs: {sh['nights_with_run']} of {sh['nights_expected']} nights completed "
            f"({sh['window_start']} to {sh['window_end']})")
    if sh["nights_killed"]:
        runs += (f" — NO RUN RECORD for {', '.join(sh['nights_killed'])} though events were written "
                 "(a run started and died)")
    if sh["nights_missing"]:
        runs += f" — no run at all on {', '.join(sh['nights_missing'])}"
    lines.append(runs + ".")

    latest = sh["latest"]
    sensors = latest.get("sensors")
    if sensors:
        # Every status VERBATIM — never mapped to healthy/unhealthy here, so a literal this renderer has
        # not met (R3 added `degraded`) cannot be shown as fine.
        lines.append("  · Sensors this run: " + " · ".join(f"{k} {v}" for k, v in sorted(sensors.items())) + ".")
    b = latest.get("baskets")
    if b is None:
        lines.append("  · Dispersion baskets this run: not recorded.")
    else:
        line = f"  · Dispersion baskets this run: {b['scanned']} of {b['resolvable']} scanned"
        if b["not_scanned"]:
            line += " — " + ", ".join(f"{t} {s}" for t, s in b["not_scanned"].items())
        lines.append(line + ".")
    p = latest.get("pulls")
    lines.append("  · Constituent price pulls this run: "
                 + (f"{p['succeeded']} of {p['attempted']} succeeded." if p else "not recorded."))
    stale = latest.get("stale_leads")
    if stale is None:
        lines.append("  · Stale active leads: not recorded.")
    elif stale:
        for s in stale:
            lines.append(f"  · STALE active lead: {s.get('display') or s['lead']} ({s['lead']}) — last tick "
                         f"{(s.get('last_tick') or '')[:10]}, {s.get('age_days')}d ago.")
    else:
        frozen = " (xcorr leads exempt: the stress gate froze the trigger)" if latest.get("xcorr_stress_frozen") else ""
        lines.append(f"  · Stale active leads: none{frozen}.")
    if sh["page_worthy"]:
        lines.append("  · Page-worthy faults since the last heartbeat:")
        for f in sh["page_worthy"]:
            span = f["first"] if f["first"] == f["last"] else f"{f['first']} to {f['last']}"
            lines.append(f"      – {f['label']} — {f['runs']} run(s), {span}")
    else:
        lines.append("  · Page-worthy faults since the last heartbeat: none.")
    return lines


# --- the §10 fault taxonomy (operational vs review-advisory) --------------------------------------

def _partition_faults(faults: list) -> tuple[list, list]:
    """Split a fault list into (operational, review-advisory) by the §10 `category` — a missing category
    defaults to operational (the conservative default: an unrecognized fault is treated as breakage)."""
    op = [f for f in faults if f.get("category", "operational") != "review-advisory"]
    adv = [f for f in faults if f.get("category") == "review-advisory"]
    return op, adv


# --- subjects (§8a) --------------------------------------------------------------------------------

def _changed_summary(changed_leads: dict) -> str:
    """A compact 'what changed this run' phrase for the state-change subject. One lead -> name it + its
    changed fields; several -> a count (the body carries the per-lead detail)."""
    if not changed_leads:
        return "state advanced"
    if len(changed_leads) == 1:
        lead, fields = next(iter(changed_leads.items()))
        fs = ", ".join(fields) if fields else "state"
        return f"{lead} ({fs})"
    return f"{len(changed_leads)} leads changed"


def _fault_summary(faults: list) -> str:
    """The FAULT subject tail: the distinct subsystem(s) that faulted this tick (bounded — the body
    carries messages)."""
    subs = []
    for f in faults:
        s = f.get("subsystem") or "unknown"
        if s not in subs:
            subs.append(s)
    if not subs:
        return "unknown"
    if len(subs) == 1:
        return subs[0]
    return f"{subs[0]} (+{len(subs) - 1} more)"


def heartbeat_subject(ctx: dict, prefix: str) -> str:
    """`[PROS] heartbeat — N active, M shadow, K changes` (§8a). The subject ENCODES state, so silence
    past the weekly floor is unambiguously *broken*, never 'calm' — the dead-man property."""
    n = ctx["ceiling"]["count"]
    m = len(ctx["shadow"])
    k = len(ctx["changed_leads"])
    changes = "no changes" if k == 0 else (f"{k} change" if k == 1 else f"{k} changes")
    return f"{prefix} heartbeat — {n} active, {m} shadow, {changes}"


def push_subject(ctx: dict, prefix: str) -> str:
    """The immediate-push subject (§8a). A PAGE-WORTHY fault (operational, or a review-advisory on a live
    lead — §10 taxonomy) outranks a state change when a tick carries both: `[PROS] FAULT: <subsystem>` else
    `[PROS] state change: <summary>`. A non-live-lead advisory never pages, so it never sets the subject."""
    pw = page_worthy_faults(ctx["faults"])
    if pw:
        return f"{prefix} FAULT: {_fault_summary(pw)}"
    return f"{prefix} state change: {_changed_summary(ctx['changed_leads'])}"


# --- body (§8a: scan stats · active digest one-line-each · shadow · queue if non-empty · faults · banner) ---

def _body(ctx: dict) -> str:
    lines: list[str] = []
    h, hb = ctx["health"], ctx["heartbeat"]

    # Scan stats — the one-glance state (also the dead-man's "is it alive" line). Faults and review-
    # advisories are counted DISTINCTLY (§10): "something broke, go fix it" and "the sensor correctly
    # punted, look eventually" are different signals — one number would lose that (a complete summary
    # is not a flat one). This is also the count-honesty fix: never '0 faults' beside faults that fired.
    op, adv = _partition_faults(ctx["faults"])
    lines.append(
        f"Scan {ctx['now']}: {h['active_live']} live · {h['active_shadow']} shadow · "
        f"{h['reverted']} reverted · {len(ctx['changed_leads'])} changed this run · "
        f"{len(op)} fault(s) · {len(adv)} for review this run.")
    # Health at a glance (§8a/§10): DEGRADED the moment an operational fault fired this cycle. A received
    # heartbeat must say "ran AND healthy" — never "OK" while faults sit in the same body (the §10
    # count-honesty rule applied to the summary line: the summary must match what fired). Liveness
    # (hb["ok"] — the silence dead-man) is the separate axis and rides alongside it.
    sh = ctx.get("source_health")
    if sh is None:
        health = "OK" if not op else f"DEGRADED — {len(op)} fault(s) this run"
    else:
        # R5: Health covers EVERY run since the previous heartbeat, not just the one sending this. A
        # fault that paged on Tuesday must still read DEGRADED on Sunday, and it names what fired.
        health = _window_health(sh)
    # M7-03: this line rides a SENT heartbeat email — a heartbeat is being sent right now, so a bare
    # "OK/BROKEN" liveness read is a tautology (the old code keyed it on the last RUN, so its BROKEN
    # branch was dead code in any sent email). Say the informative thing instead: is this send the first
    # ever, on cadence, or a CATCH-UP bridging an outage the record shows. (OK/BROKEN liveness still drives
    # the DASHBOARD — where the email isn't being sent — via hb["ok"], now keyed on the last heartbeat.)
    if not hb["ever_sent"]:
        hb_state = "first heartbeat"
    elif hb["catch_up"]:
        hb_state = (f"CATCH-UP — prior heartbeat {hb['silence_days']}d ago "
                    f"(> {hb['floor_days']}d cadence; an outage was bridged)")
    else:
        hb_state = f"on cadence — prior heartbeat {hb['silence_days']}d ago"
    lines.append(
        f"Health: {health} · Heartbeat: {hb_state} · last run {hb.get('last_run_date') or '—'}.")

    # R5: the source-health block — what the runs since the previous heartbeat say about the sources.
    if sh is not None:
        lines += ["", *_source_health_lines(sh)]

    # The over-ceiling banner rides EVERY email while breached (the §8a tripwire; the human recalibrates).
    if ctx["ceiling"]["over"]:
        lines += ["", f"⚠ {ctx['ceiling']['banner']}"]

    # Active-leads digest — one line each (§8a): display · age · latest z · verdict.
    lines += ["", "Active leads (live):"]
    if ctx["active"]:
        for s in ctx["active"]:
            lines.append(
                f"  · {s.get('display') or s['lead']} — age {_age(s.get('age_days'))}, "
                f"z={_fmt(s.get('latest_z'))}, verdict={s.get('verdict')}, "
                f"events={s.get('event_count')}")
    else:
        lines.append("  (none — xcorr spawns a live lead when a sector pair couples beyond its norm)")

    # Dispersion shadow / burn-in summary.
    lines += ["", "Dispersion shadow (burn-in):"]
    if ctx["shadow"]:
        for s in ctx["shadow"]:
            done = "complete" if s.get("burn_in_complete") else "running"
            lines.append(
                f"  · {s.get('display') or s['lead']} — z={_fmt(s.get('latest_z'))}, "
                f"{_age(s.get('shadow_days_elapsed'))}/{s.get('shadow_days_target')}d ({done})")
    else:
        lines.append("  (none)")

    # What changed this run (the push's core; empty on a quiet heartbeat).
    if ctx["changed_leads"]:
        lines += ["", "Changed this run:"]
        for lead, fields in ctx["changed_leads"].items():
            lines.append(f"  · {lead}: {', '.join(fields) if fields else 'state'}")

    # R6: every spawn/revert since the previous heartbeat, SHADOW INCLUDED. A digest on the existing
    # cadence, not a page: a shadow change still never pushes (§4b), it is simply no longer invisible.
    if "lead_changes" in ctx:
        since = (ctx.get("last_heartbeat") or "")[:10]
        lines += ["", f"Lead changes since the last heartbeat ({since or 'none sent yet'}) — shadow included:"]
        if ctx["lead_changes"]:
            for c in ctx["lead_changes"]:
                what = ", ".join(f"{ch['what']} {ch['ts'][:10]}" for ch in c["changes"])
                tag = " [shadow]" if c["shadow"] else ""
                lines.append(f"  · {c.get('display') or c['lead']}{tag} — {what}; now {c.get('status')}, "
                             f"z={_fmt(c.get('latest_z'))}")
        else:
            lines.append("  (none)")

    # Manual-resolution queue — ONLY when non-empty (§8a).
    if ctx["queue"]:
        lines += ["", "Manual-resolution queue (resolve via `pros identity resolve <ticker> --series-id S######`):"]
        for q in ctx["queue"]:
            lines.append(f"  · {q['ticker']} — {q['attempts']} attempt(s), first failed {q['first_failed_at']}")

    # Faults + advisories — the forensic log, split by §10 category (persisting items stay visible here
    # even when suppressed/not-paged). OPERATIONAL: something broke (paged, then rides the heartbeat while
    # it persists). REVIEW-ADVISORIES: a sensor correctly punted an unreliable extraction to a human —
    # surfaced but not paged, EXCEPT one on a live-lead fund (marked; it paged).
    op_recent, adv_recent = _partition_faults(ctx["recent_faults"])
    lines += ["", "Faults (recent) — operational:"]
    if op_recent:
        for f in op_recent:
            lines.append(f"  · {f['ts']} · {f.get('subsystem')}: {f.get('message')}")
    else:
        lines.append("  (none)")

    lines += ["", "Manual review — advisories (recent, not paged unless on a live lead):"]
    if adv_recent:
        for f in adv_recent:
            flag = "  [LIVE-LEAD — paged]" if f.get("on_live_lead") else ""
            lines.append(f"  · {f['ts']} · {f.get('subsystem')}: {f.get('message')}{flag}")
    else:
        lines.append("  (none)")

    return "\n".join(lines)


def render_push(ctx: dict, prefix: str) -> tuple[str, str]:
    """A state-change / fault push (§8a) as (subject, body). Immediate — the runner already decided to send
    (a NON-shadow state change or a NEW/changed fault); this only templates it."""
    return push_subject(ctx, prefix), _body(ctx)


def render_heartbeat(ctx: dict, prefix: str) -> tuple[str, str]:
    """The weekly heartbeat / dead-man (§8a) as (subject, body). Fires regardless of activity — the arriving
    email IS the liveness proof; its subject encodes state so silence past the floor means broken. The
    runner owns the cadence (M7-01): it sends on schedule and catches up a cycle it slept through, so a
    MISSING heartbeat is now an unambiguous dead-man — never a benign sleep-across-Sunday false alarm."""
    body = _body(ctx)
    floor = int(ctx.get("heartbeat", {}).get("floor_days") or 7)  # HB-NOTE-01: one clock — the configured
    note = (f"\n\nHeartbeat — silence beyond the {floor}-day floor means broken (§8a dead-man). "  # cadence, not a hardcoded 7
            "The runner owns the cadence: it sends on schedule and catches up a cycle it slept "
            "through (M7-01).")
    return heartbeat_subject(ctx, prefix), body + note
