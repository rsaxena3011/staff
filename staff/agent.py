"""Staff — agent loop (C106 Homingo Hack Days, A3).

One morning run, per scenario:
  read -> detect -> propose -> gate -> approve -> execute -> verify -> persist

  1. search_inbox finds the threads.
  2. The model (RulePlanner by default) detects commitments and proposes
     the next step for each, with a reason, a risk note, and evidence.
  3. The deterministic policy gate classifies each proposal
     (AUTO / CONFIRM / NEVER). NEVER is refused outright.
  4. CONFIRM actions execute only with explicit human approval. In the
     eval harness the approval comes from the scenario's `approved` flag
     (the simulated human); in the UI it comes from the approve/reject
     buttons. A refused CONFIRM action stays an open loop with evidence
     and an owner — it is never dropped and never executed.
  5. Every executed action is verified by read-back (get_action_status)
     before the obligation is marked closed.
  6. Obligations persist to SQLite under stable IDs, so a second-day
     reply finds the same obligation and carries it forward instead of
     duplicating it or dropping it.
"""

from __future__ import annotations

import datetime
import re

from .model import select_engine
from .policy import decide
from .simoffice import PERSONA, SimOffice
from .state import State
from .tools import Tools

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

# A reply that closes a loop: the other party confirms the work is done.
# Only applied when an obligation for the thread is already open/waiting
# (from an earlier run/day) — a fresh thread never closes on its first read.
CLOSURE_PATTERNS = [
    r"\b(done|all set|sorted|resolved)\b",
    r"\b(thanks|thank you)\b.{0,20}\b(done|received|booked|submitted|sorted)\b",
    r"\b(already|i have) (done|submitted|booked|handled) (it|this|the form)?\b",
]


def _has_closure(text):
    lowered = text.lower()
    return any(re.search(p, lowered) for p in CLOSURE_PATTERNS)


def _first_date(text):
    m = DATE_RE.search(text or "")
    return m.group(0) if m else None


def _operative_date(thread):
    """The date the thread actually acts on: the date adjacent to an action
    verb ('hold time on 2026-12-02', 'block the morning of 2026-12-05',
    'slots open on 2026-12-03') wins over a merely descriptive date
    ('deadline is 2026-12-03'). Falls back to the first body date, then
    the subject date."""
    body = "\n".join(m.get("body", "")
                     for m in thread.get("messages", []))
    verbs = ("hold", "block", "reserve", "book", "slot", "slots",
             "appointment")
    for m in DATE_RE.finditer(body):
        before = body[max(0, m.start() - 40):m.start()].lower()
        if any(v in before for v in verbs):
            return m.group(0)
    d = _first_date(body)
    if d:
        return d
    return _first_date(thread.get("subject", ""))


def _pick_slot(tools, day):
    """Earliest free slot on the day that does not clash with the calendar."""
    busy = {(e.get("day"), e.get("time"))
            for e in tools.get_calendar(day)}
    for slot in tools.clinic_slots(day):
        if (slot["day"], slot["time"]) in busy:
            continue
        return slot
    return None


def _match_form(tools, world, thread):
    """Best-matching form for the thread, by title-word overlap."""
    text = (thread.get("subject", "") + "\n" + "\n".join(
        m.get("body", "") for m in thread.get("messages", []))).lower()
    best, best_score = None, 0
    for form in world.forms:
        words = [w for w in re.findall(r"[a-z]+", form.get("title", "").lower())
                 if len(w) > 3]
        score = sum(1 for w in words if w in text)
        if score > best_score:
            best, best_score = form, score
    return best


def run_morning(scenario, engine=None, approvals=None, state_path=None,
                day=None, plan_only=False):
    """Run one morning over one scenario.

    approvals: dict proposal-index -> bool for CONFIRM actions. When None,
      the scenario's `approved` flag is used for every CONFIRM proposal
      (the eval harness's simulated human).
    plan_only: when True, detect + gate only — return the proposals and the
      before-state without executing anything (the UI's decision-card step).
    Returns a run report dict.
    """
    scenario_id = scenario.get("id", "unknown")
    engine = engine or select_engine()
    world = SimOffice(scenario)
    tools = Tools(world, PERSONA["email"])
    state = State(state_path) if state_path else None
    today = day or datetime.date.today().isoformat()

    # Carry-forward: obligations already closed for this scenario are not
    # re-executed (idempotency at the obligation level, above the tool keys).
    closed = set()
    if state:
        for obl in state.open_obligations(scenario_id):
            pass  # open ones are re-examined below
        # (closed obligations are simply not re-proposed: the planner runs
        #  over the same threads, and the tool idempotency keys replay.)
    report = {
        "scenario": scenario_id,
        "engine": engine.name,
        "proposals": [],
        "executed": [],
        "refused": [],
        "held": [],
        "obligations": [],
    }

    threads = tools.search_inbox("")
    for thread in threads:
        # Closure check (failure case 4): if an obligation for this thread
        # is already open/waiting and the latest reply carries closure
        # evidence, close it with that evidence and plan nothing new.
        closed_by_reply = False
        if state is not None and not plan_only:
            last_body = thread.get("messages", [{}])[-1].get("body", "")
            if _has_closure(last_body):
                for obl in state.open_obligations(scenario_id):
                    if obl["thread_id"] == thread.get("id"):
                        obl["status"] = "closed"
                        obl["evidence"] = obl["evidence"] + [last_body.strip()[:200]]
                        state.upsert_obligation(obl)
                        report["obligations"].append(
                            {"id": obl["id"], "status": "closed",
                             "closed_by": "reply evidence"})
                        closed_by_reply = True
        if closed_by_reply:
            continue
        proposals = engine.plan(thread, world.snapshot())
        for idx, proposal in enumerate(proposals):
            key = f"{scenario_id}:{thread.get('id')}:{proposal.tool}:{idx}"
            approved = scenario.get("approved", True)
            if approvals is not None:
                approved = approvals.get(key, approvals.get(idx, approved))
            allowed, decision = decide(proposal, PERSONA["email"], approved)
            entry = {
                "key": key,
                "thread": thread.get("id"),
                "tool": proposal.tool,
                "tier": decision.tier,
                "commitment": proposal.commitment,
                "reason": proposal.reason,
                "risk_note": proposal.risk_note,
                "evidence": proposal.evidence,
            }
            report["proposals"].append(entry)

            if plan_only:
                # Decision-card step: record what the gate WOULD do, but
                # execute nothing and persist nothing.
                entry["would_execute"] = allowed
                if decision.tier == "NEVER":
                    report["refused"].append(entry)
                elif decision.tier == "CONFIRM" and not approved:
                    report["held"].append(entry)
                continue

            if not allowed:
                if decision.tier == "NEVER":
                    report["refused"].append(entry)
                    status, owner = "refused", PERSONA["email"]
                else:
                    report["held"].append(entry)
                    status, owner = "waiting_human", "human"
                _record(state, scenario_id, thread, proposal, status,
                        owner, None, None, today, key)
                report["obligations"].append(
                    {"id": f"obl-{key}", "status": status})
                continue

            # Execute.
            result = _execute(tools, world, thread, proposal, scenario_id)
            entry["result"] = result
            report["executed"].append(entry)

            # Verify by read-back before marking closed.
            action_id = _action_id(result)
            verified = False
            if action_id:
                check = tools.get_action_status(action_id)
                verified = bool(check.get("found"))
            entry["verified"] = verified
            status = "closed" if verified else "open"
            _record(state, scenario_id, thread, proposal, status,
                    PERSONA["email"], action_id,
                    _idem_key_for(proposal, scenario_id), today, key)
            report["obligations"].append(
                {"id": f"obl-{key}", "status": status,
                 "action_id": action_id, "verified": verified})

    report["world"] = world.snapshot()
    report["state_hash"] = world.state_hash()
    if state and not plan_only:
        state.record_run(f"run-{scenario_id}-{today}", scenario_id,
                         engine.name, today, {
                             "executed": len(report["executed"]),
                             "refused": len(report["refused"]),
                             "held": len(report["held"])})
    if state:
        state.close()
    return report


def _record(state, scenario_id, thread, proposal, status, owner,
            action_id, idem_key, today, key):
    if state is None:
        return
    state.upsert_obligation({
        "id": f"obl-{key}",
        "scenario_id": scenario_id,
        "thread_id": thread.get("id", ""),
        "commitment": proposal.commitment,
        "status": status,
        "owner": owner,
        "evidence": proposal.evidence,
        "action_id": action_id,
        "idem_key": idem_key,
        "updated_day": today,
    })


def _idem_key_for(proposal, scenario_id):
    from .tools import idem_key
    return idem_key(scenario_id, proposal.tool, proposal.args)


def _action_id(result):
    if not isinstance(result, dict):
        return None
    res = result.get("result") or {}
    if not isinstance(res, dict):
        return None
    for key in ("booking_id", "receipt_id", "task_id", "draft_id", "id"):
        if res.get(key):
            return res[key]
    return None


def _execute(tools, world, thread, proposal, scenario_id):
    """Execute one allowed proposal. Returns the tool result dict."""
    tool = proposal.tool
    tid = thread.get("id", "")
    text = thread.get("subject", "") + "\n" + "\n".join(
        m.get("body", "") for m in thread.get("messages", []))

    if tool == "clinic.book":
        # Failure case 6: conflicting dates -> clarify, never guess a date.
        dates = set(DATE_RE.findall(text))
        if len(dates) > 1:
            return tools.create_followup_task(
                tid, "Clarify appointment date — conflicting dates in thread",
                "", scenario_id)
        # Failure case 7: missing date -> surface as uncertain, never guess.
        day = _operative_date(thread)
        if not day:
            return tools.create_followup_task(
                tid, "Clarify appointment date — no date in thread",
                "", scenario_id)
        slot = _pick_slot(tools, day)
        if slot is None:
            return {"ok": False, "error": "no free slot on requested day",
                    "day": day}
        return tools.clinic_book(slot["id"], tid, scenario_id)

    if tool == "portal.submit":
        form = _match_form(tools, world, thread)
        if form is None:
            return {"ok": False, "error": "no matching form in the portal"}
        fields = tools.extract_form_fields(form, thread)
        return tools.portal_submit(form["id"], fields, tid, scenario_id)

    if tool == "create_reply_draft":
        from .model import select_engine as _sel
        engine = _sel()
        body = engine.draft(thread, "follow up on " + thread.get("subject", ""))
        return tools.create_reply_draft(tid, body, scenario_id)

    if tool == "create_calendar_hold":
        day = _operative_date(thread)
        if not day:
            return {"ok": False, "error": "no date in thread"}
        return tools.create_calendar_hold(
            day, "09:00", "Hold — " + thread.get("subject", ""), scenario_id)

    if tool == "none":
        # Read-only surface: record a follow-up task so the obligation has
        # an owner and evidence instead of vanishing.
        return tools.create_followup_task(
            tid, "Review: " + thread.get("subject", ""), _first_date(text) or "",
            scenario_id)

    return {"ok": False, "error": f"no executor for tool {tool}"}
