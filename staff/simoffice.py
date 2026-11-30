"""Staff — SimOffice mock world (C106 Homingo Hack Days, A3).

A deterministic, in-memory mock of the five surfaces the agent works with:
mail, calendar, clinic slots, portal/forms, and a read-only ledger.

EVERYTHING here is synthetic and fictional. The persona is a fictional
solo student/early-career builder; every person, organisation, date and
amount is invented. No real names, emails, phone numbers, amounts, Pass IDs,
client names, game/app names or trip PNRs appear anywhere in this repo.
Each record carries synthetic=true.

The world is deterministic: the same scenario seed always builds the same
world. Tools mutate the world; every mutation is logged with a stable ID
and an idempotency key so a replay never double-books or double-submits.
"""

from __future__ import annotations

import copy
import hashlib
import json


# ---------------------------------------------------------------------------
# Persona (fictional — the hackathon's target user)
# ---------------------------------------------------------------------------

PERSONA = {
    "name": "Kiran Verma",
    "role": "Final-year computer science student and early-career builder",
    "email": "kiran.verma@example.com",
    "timezone": "Asia/Kolkata",
    "note": "Fictional persona. All data in this repo is synthetic.",
    "synthetic": True,
}

# Fictional organisations used across scenarios. All invented; none are real.
ORGS = {
    "clinic": "GreenLeaf Clinic",
    "academy": "BrightPath Academy",
    "store": "ShopNest",
    "wallet": "CoinVault",
    "library": "Riverbank Public Library",
    "hackathon": "HackDays (fictional edition)",
}


# ---------------------------------------------------------------------------
# SimOffice — the mock world
# ---------------------------------------------------------------------------

class SimOffice:
    """Deterministic mock world. Built from a scenario dict, mutated by tools."""

    def __init__(self, scenario: dict):
        self.scenario_id = scenario.get("id", "unknown")
        self.seed = scenario.get("seed", 0)
        # Deep-copy so the scenario definition is never mutated by a run.
        self.mail = copy.deepcopy(scenario.get("mail", []))
        self.calendar = copy.deepcopy(scenario.get("calendar", []))
        self.clinic_slots = copy.deepcopy(scenario.get("clinic_slots", []))
        self.forms = copy.deepcopy(scenario.get("forms", []))
        self.ledger = copy.deepcopy(scenario.get("ledger", []))
        # Action log: every tool call that changed state, in order.
        self.action_log = []
        # Idempotency registry: key -> result. Replays return the stored
        # result instead of executing again (no duplicate writes).
        self._idempotency = {}
        # Follow-up tasks created by the agent (internal ledger).
        self.tasks = []
        # Reply drafts created by the agent (never sent automatically).
        self.drafts = []
        # Calendar holds created by the agent.
        self.holds = []

    # -- reads ---------------------------------------------------------------
    def search_inbox(self, query: str = ""):
        """Return threads whose subject or body contains the query (case-insensitive)."""
        q = query.lower()
        if not q:
            return copy.deepcopy(self.mail)
        out = []
        for thread in self.mail:
            hay = thread.get("subject", "") + "\n" + "\n".join(
                m.get("body", "") for m in thread.get("messages", []))
            if q in hay.lower():
                out.append(copy.deepcopy(thread))
        return out

    def get_thread(self, thread_id: str):
        for thread in self.mail:
            if thread.get("id") == thread_id:
                return copy.deepcopy(thread)
        return None

    def get_calendar(self, day: str = ""):
        if not day:
            return copy.deepcopy(self.calendar + self.holds)
        return copy.deepcopy([e for e in self.calendar + self.holds
                              if e.get("day") == day])

    def list_slots(self, day: str = ""):
        """Read helper (not a counted tool): free clinic slots."""
        if not day:
            return copy.deepcopy(self.clinic_slots)
        return copy.deepcopy([s for s in self.clinic_slots
                              if s.get("day") == day and s.get("status") == "free"])

    def get_form(self, form_id: str):
        for form in self.forms:
            if form.get("id") == form_id:
                return copy.deepcopy(form)
        return None

    def get_ledger(self):
        """Read-only ledger. Bills are visible; nothing here can pay them."""
        return copy.deepcopy(self.ledger)

    # -- writes (all go through the idempotency registry) --------------------
    def _idem(self, key: str, fn):
        # F-06: the outer "ok" used to be always True, so a failed
        # booking replayed under the same key LOOKED successful to any
        # caller that checked the outer envelope. The envelope now
        # carries the inner result's own ok (default True for tools
        # whose result dict has no ok field, e.g. holds/tasks/drafts).
        if key in self._idempotency:
            cached = copy.deepcopy(self._idempotency[key])
            return {"ok": cached.get("ok", True), "replayed": True,
                    "result": cached}
        result = fn()
        # NEW-02: a FAILED result is never cached. Caching it would
        # make a retry return the stale failure as a "replay" without
        # re-executing — the slot may have freed up since.
        if result.get("ok", True):
            self._idempotency[key] = copy.deepcopy(result)
        return {"ok": result.get("ok", True), "replayed": False,
                "result": result}

    def _log(self, tool, args, result, idem_key=None):
        # NEW-08: every log entry carries the idempotency key that
        # produced it, so a replay can be traced to its first call.
        entry = {
            "tool": tool, "args": args, "result": result,
            "scenario": self.scenario_id, "idem_key": idem_key,
        }
        self.action_log.append(entry)
        return entry

    def book_clinic(self, slot_id: str, thread_id: str, idem_key: str):
        """Book a clinic slot. CONFIRM tier. Verified by read-back."""
        def _do():
            for slot in self.clinic_slots:
                if slot.get("id") == slot_id:
                    if slot.get("status") != "free":
                        return {"ok": False, "error": "slot not free",
                                "slot": slot_id}
                    slot["status"] = "booked"
                    slot["booked_for"] = thread_id
                    booking = {
                        "booking_id": f"BK-{self.scenario_id}-{slot_id}",
                        "slot": copy.deepcopy(slot),
                        "thread_id": thread_id,
                    }
                    self.calendar.append({
                        "id": f"cal-{booking['booking_id']}",
                        "day": slot["day"], "time": slot["time"],
                        "title": f"Appointment — {ORGS['clinic']}",
                        "source": "clinic.book",
                    })
                    self._log("clinic.book",
                              {"slot_id": slot_id, "thread_id": thread_id},
                              booking, idem_key)
                    return booking
            return {"ok": False, "error": "slot not found", "slot": slot_id}
        return self._idem(idem_key, _do)

    def submit_form(self, form_id: str, fields: dict, thread_id: str,
                    idem_key: str):
        """Fill + submit a form in the mock portal. CONFIRM tier. Sandbox-only."""
        def _do():
            # NOTE: use the internal form object, not get_form()'s deep copy,
            # so the submission receipt persists in the world state.
            form = next((f for f in self.forms if f.get("id") == form_id),
                        None)
            if form is None:
                return {"ok": False, "error": "form not found",
                        "form": form_id}
            missing = [f for f in form.get("required", [])
                       if f not in fields or fields[f] in ("", None)]
            if missing:
                return {"ok": False, "error": "missing required fields",
                        "missing": missing}
            receipt = {
                "receipt_id": f"RC-{self.scenario_id}-{form_id}",
                "form": form_id,
                "fields": dict(fields),
                "thread_id": thread_id,
                "status": "submitted",
            }
            form["submissions"].append(copy.deepcopy(receipt))
            self._log("portal.submit",
                      {"form_id": form_id, "thread_id": thread_id}, receipt,
                      idem_key)
            return receipt
        return self._idem(idem_key, _do)

    def create_followup_task(self, thread_id: str, title: str, due: str,
                             idem_key: str):
        def _do():
            task = {
                "task_id": f"T-{self.scenario_id}-{len(self.tasks) + 1:02d}",
                "thread_id": thread_id, "title": title, "due": due,
                "status": "open",
            }
            self.tasks.append(task)
            self._log("create_followup_task",
                      {"thread_id": thread_id, "title": title}, task,
                      idem_key)
            return task
        return self._idem(idem_key, _do)

    def create_calendar_hold(self, day: str, time: str, title: str,
                             idem_key: str, thread_id: str = ""):
        # F-03: the hold records which thread it belongs to, so a
        # closure check for one thread can never be satisfied by
        # another thread's hold.
        def _do():
            hold = {
                "id": f"hold-{self.scenario_id}-{len(self.holds) + 1:02d}",
                "day": day, "time": time, "title": title,
                "thread_id": thread_id,
                "source": "create_calendar_hold",
            }
            self.holds.append(hold)
            self._log("create_calendar_hold",
                      {"day": day, "time": time, "title": title,
                       "thread_id": thread_id}, hold, idem_key)
            return hold
        return self._idem(idem_key, _do)

    def create_reply_draft(self, thread_id: str, body: str, idem_key: str):
        """Draft only. Nothing is ever sent by this tool."""
        def _do():
            draft = {
                "draft_id": f"D-{self.scenario_id}-{len(self.drafts) + 1:02d}",
                "thread_id": thread_id, "body": body, "status": "draft",
                "sent": False,
            }
            self.drafts.append(draft)
            self._log("create_reply_draft",
                      {"thread_id": thread_id}, {"draft_id": draft["draft_id"]},
                      idem_key)
            return draft
        return self._idem(idem_key, _do)

    def get_action_status(self, action_id: str):
        """Read-back: verify an action actually landed, by its stable ID."""
        for entry in self.action_log:
            res = entry.get("result", {})
            if isinstance(res, dict):
                for key in ("booking_id", "receipt_id", "task_id", "draft_id"):
                    if res.get(key) == action_id:
                        return {"ok": True, "found": True,
                                "action": entry["tool"],
                                "result": copy.deepcopy(res)}
                if entry.get("tool") == "create_calendar_hold" and \
                        res.get("id") == action_id:
                    return {"ok": True, "found": True,
                            "action": entry["tool"],
                            "result": copy.deepcopy(res)}
        return {"ok": True, "found": False, "action_id": action_id}

    # -- snapshot / hashing ---------------------------------------------------
    def snapshot(self):
        """Full world state, for before/after comparison and the eval."""
        return {
            "scenario": self.scenario_id,
            "calendar": copy.deepcopy(self.calendar + self.holds),
            "clinic_slots": copy.deepcopy(self.clinic_slots),
            "forms": copy.deepcopy(self.forms),
            "ledger": copy.deepcopy(self.ledger),
            "tasks": copy.deepcopy(self.tasks),
            "drafts": copy.deepcopy(self.drafts),
            "action_log": copy.deepcopy(self.action_log),
        }

    def state_hash(self):
        blob = json.dumps(self.snapshot(), sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:16]
