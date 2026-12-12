"""Dashboard view-models — pure folds of the fossil record (spec §11).

Every function here shapes stored events/snapshots into what a panel renders. NO streamlit import, NO
writes, NO recompute or fetch: the dashboard reads the record the runner already wrote (CONTRACT §11 —
"read-only means read-only"). Keeping the shaping here (not in the Streamlit shell) makes it testable
without a browser and keeps the render layer thin.

The panels (spec §11 / rev13 §8b): ranked active leads · per-lead timeline (thaw-backward) · the
dispersion **shadow panel** (burn-in clock, honestly-empty until §4b is wired) · the manual-resolution
queue · registry health · the unknown-type panel (empty in v1, built anyway for v2 writers) · the fault
log · the **macro catalog** (`off-thesis-real`, read-only context — never a trade/tilt trigger, never a
regime-forming alert stream) · the **launch panel** (recorded launches, survey-only, never pushed) · the
**coverage / dormant-pile** map (the §10 blindness map, ranked) · the §8a ceiling tripwire · run
history / the weekly dead-man.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, timedelta
from typing import Iterable, Mapping

from prospector.fold.fold import active_nonshadow, fold
from prospector.store.envelope import SYSTEM_LEAD, parse_ts

# The dormant/coverage dispositions the corroboration pass records on `_system` (launch_corroboration.py).
# `match` is NOT here — it accretes onto a live lead, so it shows in that lead's timeline, not the pile.
DORMANT_DISPOSITIONS = ("holdings_unavailable", "sectors_unresolved", "no_dominant_sector",
                        "dormant_no_match")


def _payload(row: Mapping) -> dict:
    """Parse an event row's payload (canonical-JSON text from the registry, or an already-dict)."""
    raw = row["payload"]
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _days_between(earlier: str | None, later: str | None) -> int | None:
    """Whole days from `earlier` to `later` (both ISO-8601 UTC), or None if either is missing/unparseable.
    Never raises — a malformed timestamp in the record must not blank the whole panel."""
    if not earlier or not later:
        return None
    try:
        return (parse_ts(later) - parse_ts(earlier)).days
    except Exception:
        return None


def _calendar_days_between(earlier: str | None, later: str | None) -> int | None:
    """UTC CALENDAR days from `earlier` to `later`, or None if either is missing/unparseable. Unlike
    `_days_between` (elapsed 24h periods) this does not move with the second a run happens to start: a
    daily run that begins one second earlier than yesterday's still counts one day. Staleness is counted
    this way so a threshold of N days means N missed nightly runs, never N-and-a-jitter."""
    if not earlier or not later:
        return None
    try:
        return (parse_ts(later).date() - parse_ts(earlier).date()).days
    except Exception:
        return None


# --- the lead-state panels (folds of the event record) ------------------------------------------

# Source-health R4. The events that prove a sensor LOOKED at an active lead on a run: the per-run ticks
# of both spawners, plus xcorr's departure (written with the spawn). A lead's newest one of these is its
# "last tick". Deliberately NOT lead.spawned / *.reverted / corroborations / verdicts: those are state
# or accretion, and an accretion landing on a lead says nothing about whether its sensor is still alive.
TICK_CLASS_TYPES = ("xcorr.tick", "xcorr.departure", "dispersion.tick")


def last_tick_ts(rows: Iterable[Mapping]) -> str | None:
    """The ts of a lead's newest tick-class event (`TICK_CLASS_TYPES`), or None if it has none. Read
    beside the fold, never inside it: the fold is a pure function of events with no clock, and it stays
    that way (source-health R4) — age is a property of the READ, computed against the reader's `now`."""
    last = None
    for r in rows:
        if r["type"] in TICK_CLASS_TYPES and (last is None or r["ts"] > last):
            last = r["ts"]
    return last


def last_tick_by_lead(registry) -> dict:
    """`{lead -> its last tick-class ts (or None)}` for every real lead — the read surfaces' age column
    (`pros lead list`, the dashboard lead tables, the board snapshot)."""
    return {lead: last_tick_ts(registry.events_for_lead(lead))
            for lead in registry.all_leads() if lead != SYSTEM_LEAD}


def stale_active_leads(registry, now: str, stale_days: int, *, skip_spawners: Iterable[str] = ()) -> list[dict]:
    """Source-health R4 — every ACTIVE lead (shadow included) whose last tick-class event is more than
    `stale_days` UTC calendar days before `now`. An active lead is ticked on every run by its sensor, so
    one that has stopped ticking means the sensor stopped reaching it (the 2026-11 blackout left two
    dispersion leads `active` on a four-week-old z, indistinguishable from healthy ones).

    `skip_spawners` exempts a whole spawner for this read — the runner passes `("xcorr",)` on a run the
    stress gate froze, where an active xcorr pair emits nothing BY CONTRACT (§4a).

    A lead with no tick-class event at all is aged from its spawn; one with neither is skipped — its age
    cannot be attributed, and a guessed age presented as fact is worse than no row."""
    skip = frozenset(skip_spawners)
    out = []
    for lead in registry.all_leads():
        if lead == SYSTEM_LEAD:
            continue
        rows = registry.events_for_lead(lead)
        state = fold(rows)
        if state.get("status") != "active" or state.get("spawner") in skip:
            continue
        last = last_tick_ts(rows) or state.get("spawned_at")
        age = _calendar_days_between(last, now)
        if age is not None and age > int(stale_days):
            out.append({"lead": lead, "display": state.get("display"), "spawner": state.get("spawner"),
                        "shadow": bool(state.get("shadow")), "last_tick": last, "age_days": age})
    return out


def fold_all_leads(registry) -> list[dict]:
    """Fold every real lead (all leads but `_system`, which is infra — faults/queue/runs, never a lead).
    The single read the lead-state panels share, so the record is folded once per view."""
    return [fold(registry.events_for_lead(lead))
            for lead in registry.all_leads() if lead != SYSTEM_LEAD]


def rank_active_leads(states: Iterable[dict]) -> list[dict]:
    """The ranked active-leads panel: the LIVE leads (active, non-shadow — `active_nonshadow`, the same
    §8a/paging/digest filter), ranked recency × magnitude (newest spawn first, then larger |z|). This is
    where the wired xcorr (§4a) firings surface."""
    # N10: `off-thesis-real` is INERT — a real-but-macro/sector regime, deliberately set aside, whose home
    # is the read-only `macro_catalog` context panel (CLAUDE.md: never a trade/tilt trigger). It must NEVER
    # surface in the actionable "real evidence" list, or a viewer reads a macro lead as a live signal.
    # `active_nonshadow` keys on status+shadow only (verdict is display-only in the fold), so the verdict
    # is filtered here at the panel boundary — the lead stays visible in `macro_catalog`, just not here.
    live = [s for s in active_nonshadow(list(states)) if s.get("verdict") != "off-thesis-real"]
    return sorted(live, key=lambda s: ((s.get("spawned_at") or ""), abs(s.get("latest_z") or 0.0)),
                  reverse=True)


def shadow_panel(states: Iterable[dict], now: str, shadow_days: int) -> list[dict]:
    """The dispersion **shadow** panel + burn-in clock: active shadow leads (spawner dispersion), each
    with days-since-spawn vs `shadow_days` (DEFAULT 90) and whether burn-in is complete. Honestly-EMPTY
    until §4b/§9e is wired (dispersion needs the holdings/constituent-price vertical) — an empty list
    renders "dispersion: not yet wired", never a faked record. The clock only SURFACES readiness;
    promotion is a human config flip (`dispersion.paging`), never auto (§9e CONTRACT)."""
    out = []
    for s in states:
        if s.get("status") == "active" and s.get("shadow") and s.get("spawner") == "dispersion":
            elapsed = _days_between(s.get("spawned_at"), now)
            out.append({**s, "shadow_days_elapsed": elapsed, "shadow_days_target": int(shadow_days),
                        "burn_in_complete": elapsed is not None and elapsed >= int(shadow_days)})
    return out


def ceiling_status(states: Iterable[dict], ceiling: int) -> dict:
    """The §8a active-lead ceiling tripwire: the live (non-shadow) count vs the configured ceiling.
    `over` is a HUMAN-recalibration tripwire, never an auto-tune (standing-review CONTRACT) — the banner
    says 'tighten thresholds, or the regime changed', it does not move a threshold."""
    n = len(active_nonshadow(list(states)))
    over = n > int(ceiling)
    return {"count": n, "ceiling": int(ceiling), "over": over,
            "banner": (f"Over ceiling ({n}/{ceiling}): tighten thresholds, or the regime changed — "
                       "either way, review." if over else None)}


def macro_catalog(states: Iterable[dict]) -> list[dict]:
    """The read-only **macro catalog**: leads whose current verdict is `off-thesis-real` (real but
    off-thesis macro/sector regime). CONTRACT (CLAUDE.md): read-only context for human adjudication —
    NEVER a trade/tilt trigger, never piped anywhere as actionable, never a 'regime forming' alert
    stream. Rendering it is consultation; the correct action on a detected macro regime is none."""
    return [s for s in states if s.get("verdict") == "off-thesis-real"]


def unknown_type_summary(states: Iterable[dict]) -> dict:
    """The unknown-type panel — event types outside the v1 vocabulary, aggregated across all leads.
    Empty in v1 (built anyway, spec §11): it is exactly where a v2 writer's new type first surfaces,
    counted and referenced, never a crash."""
    counts: Counter = Counter()
    items: list[dict] = []
    for s in states:
        u = s.get("unknown_types") or {}
        for it in u.get("items", []):
            counts[it.get("type")] += 1
            items.append({"lead": s.get("lead"), **it})
    return {"counts": dict(counts), "items": items}


def registry_health(states: Iterable[dict]) -> dict:
    """Operational registry health: lead counts by disposition + a verdict histogram. Not decision-
    driving — a legibility panel."""
    states = list(states)
    live = active_nonshadow(states)
    shadow = [s for s in states if s.get("status") == "active" and s.get("shadow")]
    reverted = [s for s in states if s.get("status") == "reverted"]
    verdicts = Counter(s.get("verdict") for s in states)
    return {"total": len(states), "active_live": len(live), "active_shadow": len(shadow),
            "reverted": len(reverted), "verdicts": dict(verdicts)}


def capture_inventory_counts(states: Iterable[dict]) -> dict:
    """Per-lead discourse-capture count (§6 capture inventory, §8b) — how many captures each lead has
    accrued, from the fold's `capture_inventory`. A read-only legibility line (build note §3h: a tiny
    count-per-lead, not a new page); v1 never READS a capture, so this counts, never renders, content.
    Leads with zero captures are omitted (keep the line short)."""
    return {s.get("lead"): len(s.get("capture_inventory") or [])
            for s in states if (s.get("capture_inventory") or [])}


# --- the _system panels (faults, launches, coverage, run history) -------------------------------


def fault_log(registry, limit: int | None = 100) -> list[dict]:
    """The fault log — every `fault` event, most recent first. Carries the §10 `category` (operational |
    review-advisory, default operational for legacy faults) + `on_live_lead`, so the email and the
    dashboard render the two classes distinctly: an OPERATIONAL fault is 'something broke, go fix it' (it
    paged); a REVIEW-ADVISORY is a sensor correctly punting an unreliable extraction to a human (surfaced,
    not paged unless on a live-lead fund). Forensic record of everything that was flagged."""
    rows = registry.events_by_type("fault")
    out = []
    for r in rows:
        p = _payload(r)
        out.append({"ts": r["ts"], "lead": r["lead"], "subsystem": p.get("subsystem"),
                    "message": p.get("message"), "category": p.get("category", "operational"),
                    "on_live_lead": bool(p.get("on_live_lead", False))})
    out.sort(key=lambda e: e["ts"], reverse=True)
    return out if limit is None else out[:limit]


def fault_log_by_category(registry, limit: int = 20) -> tuple[list[dict], list[dict]]:
    """The fault log split by §10 category FIRST, then limited: `(operational, review_advisory)`, each
    most-recent-first and at most `limit` long (source-health R10).

    The order matters. Taking the newest N faults and partitioning afterwards lets one class crowd the
    other out: every run writes ~20 review-advisories on a single `ts`, so "the 20 newest faults" is one
    run's advisories and an operational fault from any earlier run never reaches the heartbeat body."""
    everything = fault_log(registry, limit=None)
    op = [f for f in everything if f.get("category", "operational") != "review-advisory"]
    adv = [f for f in everything if f.get("category") == "review-advisory"]
    return op[:limit], adv[:limit]


def lead_changes_since(registry, since_ts: str | None) -> list[dict]:
    """Source-health R6 — every lead that SPAWNED or REVERTED after `since_ts` (ever, when None), shadow
    leads INCLUDED, with its current folded state and latest z. The heartbeat's "since last heartbeat"
    digest: a non-shadow change already pushed when it happened; a shadow dispersion change does not, by
    CONTRACT (§4b), and still does not — this is a digest on the existing weekly cadence, never a page.
    Most recent change first."""
    out = []
    for lead in registry.all_leads():
        if lead == SYSTEM_LEAD:
            continue
        rows = registry.events_for_lead(lead)
        changes = [{"what": "spawned" if r["type"] == "lead.spawned" else "reverted", "ts": r["ts"]}
                   for r in rows
                   if (r["type"] == "lead.spawned" or r["type"].endswith(".reverted"))
                   and (since_ts is None or r["ts"] > since_ts)]
        if not changes:
            continue
        state = fold(rows)
        out.append({"lead": lead, "display": state.get("display"), "spawner": state.get("spawner"),
                    "shadow": bool(state.get("shadow")), "status": state.get("status"),
                    "latest_z": state.get("latest_z"), "changes": changes})
    out.sort(key=lambda c: (c["changes"][-1]["ts"], c["lead"]), reverse=True)
    return out


def _fault_label(f: Mapping) -> str:
    """How a fault is NAMED in the health line: its stable `key` (the nuisance-suppression identity — no
    URL, count or date), else its subsystem. A key that does not already begin with the subsystem is
    shown beside it, so `XLK:429` reads as `sensor.dispersion [XLK:429]`."""
    sub, key = f.get("subsystem") or "unknown", f.get("key")
    if not key:
        return sub
    return key if str(key).startswith(sub) else f"{sub} [{key}]"


_BASKET_SCANNED = "scanned"


def source_health(run_logs: Iterable[Mapping], event_dates: Iterable[str], since_ts: str | None,
                  now: str, page_worthy) -> dict:
    """Source-health R5 — what the runs SINCE THE PREVIOUS HEARTBEAT say about the sources and sensors,
    for the heartbeat body. Pure over already-loaded records: `run_logs` are the run-log dicts written
    after `since_ts` (oldest first, the SENDING run last — the runner appends it, since its own log is not
    written until after the email), `event_dates` the UTC dates on which any event was appended in the
    window, `page_worthy` the ONE §10 predicate (`fault_taxonomy.page_worthy_faults`, passed in so this
    module needs no import from the runner package).

    Why a window and not one run: the heartbeat used to read Health from the SENDING run alone, so a
    fault that paged on Tuesday was followed by an OK heartbeat on Sunday, and four heartbeats read OK
    across the 2026-11 blackout.

    Returns:
      - `nights_expected` / `nights_with_run` — one run is expected per UTC calendar night from the night
        after the previous heartbeat through tonight; `nights_killed` are the nights with EVENTS but no
        run record (a run that started and died), `nights_missing` the nights with neither;
      - `page_worthy` — each distinct page-worthy fault in the window: `{label, runs, first, last}`;
      - `latest` — the sending run's own account: `sensors`, `baskets` (scanned / resolvable / the ones
        not scanned, by name), `pulls` (constituent pulls succeeded / attempted), `stale_leads`,
        `xcorr_stress_frozen`. A field the run-log does not carry (a log written before the field
        existed) is None — rendered as "not recorded", never as healthy."""
    logs = [dict(l) for l in run_logs]
    end = parse_ts(now).date()
    if since_ts:
        start = parse_ts(since_ts).date() + timedelta(days=1)
    else:
        dates = sorted(l["date"] for l in logs if l.get("date"))
        start = date.fromisoformat(dates[0]) if dates else end
    if start > end:      # a second heartbeat on the same night (a manual --heartbeat): tonight is the window
        start = end
    nights = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    ran = {l.get("date") for l in logs}
    had_events = set(event_dates)
    killed = [d for d in nights if d not in ran and d in had_events]
    missing = [d for d in nights if d not in ran and d not in had_events]

    seen: dict[str, dict] = {}
    for l in logs:
        for f in page_worthy(l.get("faults") or []):
            label = _fault_label(f)
            entry = seen.setdefault(label, {"label": label, "runs": 0, "first": l.get("date"),
                                            "last": l.get("date"), "_run": None})
            if entry["_run"] != l.get("run_id"):       # count RUNS a fault appeared in, not occurrences
                entry["runs"] += 1
                entry["_run"] = l.get("run_id")
            entry["last"] = l.get("date")
    faults = sorted(({k: v for k, v in e.items() if k != "_run"} for e in seen.values()),
                    key=lambda e: (-e["runs"], e["label"]))

    latest = logs[-1] if logs else {}
    baskets_raw = latest.get("dispersion_baskets")
    baskets = None
    if isinstance(baskets_raw, Mapping):
        resolvable = {t: s for t, s in baskets_raw.items() if s != "unresolved"}
        baskets = {"scanned": sum(1 for s in resolvable.values() if s == _BASKET_SCANNED),
                   "resolvable": len(resolvable), "configured": len(baskets_raw),
                   "not_scanned": {t: s for t, s in sorted(baskets_raw.items()) if s != _BASKET_SCANNED}}
    pulls_raw = (latest.get("price_pulls") or {}).get("constituent") if "price_pulls" in latest else None
    pulls = None
    if isinstance(pulls_raw, Mapping):
        pulls = {"attempted": int(pulls_raw.get("attempted", 0)), "succeeded": int(pulls_raw.get("succeeded", 0))}

    return {
        "since": since_ts, "window_start": nights[0], "window_end": nights[-1],
        "nights_expected": len(nights), "nights_with_run": len([d for d in nights if d in ran]),
        "nights_killed": killed, "nights_missing": missing, "runs": len(logs),
        "page_worthy": faults,
        "latest": {"sensors": latest.get("sensors"), "baskets": baskets, "pulls": pulls,
                   "stale_leads": latest.get("stale_leads") if "stale_leads" in latest else None,
                   "xcorr_stress_frozen": bool(latest.get("xcorr_stress_frozen", False))},
    }


def launch_panel(registry) -> list[dict]:
    """The read-only **launch panel**: recorded launch DETECTIONS of LISTED funds (`launch.unverified` on
    `_system`, WITH a ticker), most recent first. Survey-only, never pushed (spec §11) — a cluster of
    unmatched launches in a novel area is itself worth pulling up, not a stream that pages.

    Two deliberate omissions (both honest, neither hides data):
    - The fund **name is not surfaced** — the mf-tickers feed carries none (the launch sensor records
      `name_raw=None`), so it is structurally empty at the survey stage; the column returns when the deferred
      name-enrichment slice lands (see sensors/launch.py). A column of "—" would signal missing-data where
      the truth is not-yet-enriched.
    - **Unlisted detections** (a series the mf feed lists with an EMPTY symbol — a fund with no ticker) are
      filtered from this listed-launch table, but KEPT COUNTED as a coverage fact (`unlisted_launch_count`) —
      the append-only record keeps every detection; this is a view filter, never a silently-hidden blind spot."""
    out = []
    for r in registry.events_by_type("launch.unverified"):
        p = _payload(r)
        ticker = p.get("ticker")
        if not ticker:  # an unlisted series (empty mf symbol) — counted below, not a listed-launch survey row
            continue
        out.append({"ts": r["ts"], "ticker": ticker, "series_id": p.get("series_id"),
                    "detected_at": p.get("detected_at") or r["ts"]})
    out.sort(key=lambda e: e["ts"], reverse=True)
    return out


def unlisted_launch_count(registry) -> int:
    """The count of `launch.unverified` detections with NO ticker — a series the mf feed lists with an empty
    symbol (a fund the universe detected but can't yet resolve to a ticker). `launch_panel` filters these out
    of the listed-launch survey; this keeps them a VISIBLE coverage fact (never a silently-hidden blind spot).
    The append-only record keeps every detection regardless."""
    return sum(1 for r in registry.events_by_type("launch.unverified") if not _payload(r).get("ticker"))


def dormant_pile(registry) -> dict:
    """The **coverage / dormant-pile** map (the §10 blindness map, spec §11): the LATEST corroboration
    disposition per launched fund that landed dormant on `_system`, grouped by disposition and ranked by
    count. This is the honest coverage gap — which issuers/dispositions the intake can't yet resolve — and
    the roadmap for widening it (holdings parsers, SOI). `match` never appears (it accretes onto a live
    lead). Renders empty/sparse honestly (corroboration is bounded on the holdings-corroboration SLOT)."""
    rows = registry.events_by_type("launch")
    latest: dict[str, tuple] = {}  # series_id -> ((ts, event_id), payload) — keep the newest per fund
    for r in rows:
        if r["lead"] != SYSTEM_LEAD:
            continue  # a `match` is on the accreted lead, not the pile
        p = _payload(r)
        sid = p.get("series_id")
        if sid is None:
            continue
        key = (r["ts"], str(r["event_id"]))
        if sid not in latest or key > latest[sid][0]:
            latest[sid] = (key, p)
    groups: dict[str, list] = {}
    for sid, (_key, p) in latest.items():
        disp = p.get("corroboration", "unknown")
        groups.setdefault(disp, []).append(
            {"series_id": sid, "ticker": p.get("ticker"), "detected_at": p.get("detected_at"),
             "sectors": p.get("concentration_sectors")})
    counts = {d: len(v) for d, v in groups.items()}
    # Ranked: known dormant dispositions in their canonical order, then anything else by count desc.
    order = {d: i for i, d in enumerate(DORMANT_DISPOSITIONS)}
    ranked = sorted(counts, key=lambda d: (order.get(d, len(order)), -counts[d]))
    return {"by_disposition": groups, "counts": counts, "ranked": ranked,
            "total": sum(counts.values())}


def last_heartbeat_sent(registry) -> str | None:
    """The `ts` of the most-recent `heartbeat.sent` event (M7-01) — the ONE 'last heartbeat sent' fact,
    folded from the append-only `_system` stream (`events_by_type` is ts-ordered, so `[-1]` is newest).
    None if the dead-man has never sent. Both the sender's cadence gate (`runner.heartbeat_is_due`) and
    the dead-man's liveness (`heartbeat`, below) read THIS one fact — never the last RUN."""
    rows = registry.events_by_type("heartbeat.sent")
    return rows[-1]["ts"] if rows else None


def heartbeat(runs: Iterable[Mapping], now: str, last_heartbeat_sent: str | None = None,
              *, floor_days: int = 7) -> dict:
    """The weekly dead-man (spec §10, CONTRACT). Liveness keys on the last HEARTBEAT SENT, NOT the last
    run — M7-03: the email is generated BY a run, so "silence since last run" is a tautology that always
    reads OK in any sent email, making the BROKEN branch dead code. `ok` iff a heartbeat was sent within
    `floor_days`; silence beyond the floor unambiguously means BROKEN. NEVER sent -> ok False (nothing has
    ever confirmed the channel). `catch_up` flags a bridged outage (silence > floor — a heartbeat sent
    now is making up a missed cycle). `runs` supplies only the informational last-run line."""
    runs = list(runs)
    last_run = runs[0] if runs else None
    ever = last_heartbeat_sent is not None
    # UTC CALENDAR days — the SAME clock `runner.heartbeat_is_due` gates on (source-health R11; one clock,
    # one source). Elapsed 24h periods read a weekly send as "6d ago" whenever tonight's run starts a
    # second before last week's, which is the jitter that made the weekly heartbeat fire every 8 days.
    silence = _calendar_days_between(last_heartbeat_sent, now) if ever else None
    ok = ever and silence is not None and silence <= int(floor_days)
    catch_up = ever and silence is not None and silence > int(floor_days)
    if not ever:
        reason = "no heartbeat ever sent — the dead-man channel is unconfirmed"
    elif ok:
        reason = None
    elif silence is None:
        reason = "last heartbeat ts unparseable"
    else:
        reason = f"silence {silence}d > {floor_days}d floor — broken"
    return {"ok": ok, "ever_sent": ever, "last_sent_ts": last_heartbeat_sent,
            "silence_days": silence, "floor_days": int(floor_days), "catch_up": catch_up,
            "reason": reason,
            "last_run_ts": last_run["ts"] if last_run else None,
            "last_run_date": last_run["date"] if last_run else None}


def manual_queue(machine) -> list[dict]:
    """The manual-resolution queue (§2): tickers awaiting a human EDGAR verification. `machine` is a
    read-only ResolutionMachine (EDGAR/registry not touched). Each row: ticker, when it first failed,
    last attempt, attempt count, and the original detection time."""
    out = []
    for row in machine.manual_queue():
        out.append({"ticker": row["ticker"], "first_failed_at": row["first_failed_at"],
                    "last_attempt_at": row["last_attempt_at"], "attempts": row["attempts"],
                    "detected_at": row["detected_at"]})
    return out


def lead_timeline(registry, lead: str) -> list[dict]:
    """The per-lead event timeline (the thaw-backward forensic view): every event on a lead in
    (ts, event_id) order, each with a short payload summary. Read-only; the fold of these IS the lead."""
    out = []
    for r in registry.events_for_lead(lead):
        p = _payload(r)
        summary = p.get("display") or p.get("corroboration") or p.get("subsystem") or ""
        out.append({"ts": r["ts"], "type": r["type"], "event_id": r["event_id"],
                    "summary": str(summary)})
    return out
