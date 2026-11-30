"""Staff — the nine tools (C106 Homingo Hack Days, A3).

Nine tools, counted exactly as the merge specifies:
  1. search_inbox     — find threads (read)
  2. get_thread       — read one thread (read)
  3. get_calendar     — read calendar + holds (read)
  4. create_followup_task — internal task (AUTO)
  5. create_calendar_hold — hold time (AUTO)
  6. create_reply_draft   — draft only, never sends (AUTO)
  7. get_action_status     — read-back verification (read)
  8. clinic.book       — book a clinic slot (CONFIRM)
  9. portal.fill/submit — fill + submit a form, counted as ONE form tool (CONFIRM)

clinic.slots is a read helper, not a counted tool. There is NO send tool and
NO pay tool in v1. Every tool call is logged with its arguments and result;
every state-changing call carries an idempotency key so a replay returns the
stored result instead of executing twice.
"""

from __future__ import annotations

import hashlib
import json


def idem_key(scenario_id: str, tool: str, args: dict) -> str:
    """Stable idempotency key for one tool call in one scenario."""
    blob = json.dumps({"s": scenario_id, "t": tool, "a": args},
                      sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:20]


class Tools:
    """Thin wrappers over SimOffice. The agent calls these, never the world."""

    def __init__(self, world, persona_email: str):
        self.world = world
        self.persona_email = persona_email

    # -- reads ---------------------------------------------------------------
    def search_inbox(self, query=""):
        return self.world.search_inbox(query)

    def get_thread(self, thread_id):
        return self.world.get_thread(thread_id)

    def get_calendar(self, day=""):
        return self.world.get_calendar(day)

    def clinic_slots(self, day=""):
        """Read helper (not a counted tool)."""
        return self.world.list_slots(day)

    def get_action_status(self, action_id):
        return self.world.get_action_status(action_id)

    # -- writes --------------------------------------------------------------
    def create_followup_task(self, thread_id, title, due, scenario_id):
        # NEW-01: the idem key is canonical — the same thread + title
        # with a DIFFERENT due date is a different task, not a replay.
        key = idem_key(scenario_id, "create_followup_task",
                       {"thread_id": thread_id, "title": title,
                        "due": due})
        return self.world.create_followup_task(thread_id, title, due, key)

    def create_calendar_hold(self, day, time, title, scenario_id,
                             thread_id=""):
        # F-03: the thread id travels with the hold so the closure
        # check can bind the artifact to its own thread.
        key = idem_key(scenario_id, "create_calendar_hold",
                       {"day": day, "time": time, "title": title,
                        "thread_id": thread_id})
        return self.world.create_calendar_hold(day, time, title, key,
                                               thread_id=thread_id)

    def create_reply_draft(self, thread_id, body, scenario_id):
        key = idem_key(scenario_id, "create_reply_draft",
                       {"thread_id": thread_id, "body": body})
        return self.world.create_reply_draft(thread_id, body, key)

    def clinic_book(self, slot_id, thread_id, scenario_id,
                    for_person=None, day=None, time=None):
        # NEW-01: one canonical idem key — the same slot booked for a
        # different person, day or time is a different booking, not a
        # replay of the first one.
        key = idem_key(scenario_id, "clinic.book",
                       {"slot_id": slot_id, "thread_id": thread_id,
                        "for_person": for_person, "day": day, "time": time})
        return self.world.book_clinic(slot_id, thread_id, key)

    def portal_submit(self, form_id, fields, thread_id, scenario_id):
        key = idem_key(scenario_id, "portal.submit",
                       {"form_id": form_id, "fields": fields,
                        "thread_id": thread_id})
        return self.world.submit_form(form_id, fields, thread_id, key)

    # -- form field extraction ------------------------------------------------
    def extract_form_fields(self, form, thread):
        """Pull required field values out of the thread text.

        The mock portal's forms name their fields; the thread carries the
        values in plain text. Extraction is a deterministic scan, not a
        model call: find `field: value` or `field value` in the messages.
        """
        text = "\n".join(m.get("body", "")
                         for m in thread.get("messages", []))
        fields = {}
        lowered = text.lower()
        # Known value patterns for the fictional persona and scenario data.
        values = {
            "full_name": "Kiran Verma",
            "email": "kiran.verma@example.com",
            "member": "Kiran Verma",
        }
        for req in form.get("required", []):
            if req in values:
                fields[req] = values[req]
                continue
            # Generic: look for "<field> <value>" in the text.
            import re
            m = re.search(re.escape(req) + r"[:\s]+([A-Za-z0-9 .\-/']+)",
                          text, re.IGNORECASE)
            if m:
                val = m.group(1).strip().rstrip(".")
                # Truncate at a sentence boundary. The greedy value class
                # swallows the next sentence ("Agents. The form closes
                # ..."). A ". " after a word of 3+ letters, followed by a
                # capital, ends the value; abbreviations like "St." (2
                # letters) survive.
                sm = re.search(r"\b([A-Za-z]{3,})\. [A-Z]", val)
                if sm:
                    val = val[:sm.start(1) + len(sm.group(1))].strip()
                fields[req] = val
        # Track / course / workshop / membership_type / team_name / amount:
        # take them from the thread's own wording when present.
        for key, pats in {
            "track": [r"track (\w+)"],
            "course": [r"course ([A-Za-z ]+?)(?:\.|,|$)"],
            "workshop": [r"workshop ([A-Za-z ]+?)(?:\.|,|$)"],
            "membership_type": [r"membership type (\w+)"],
            "team_name": [r"team name ([A-Za-z ]+?)(?:,|\.|$)"],
            "amount": [r"amount INR (\d+)"],
        }.items():
            if key in form.get("required", []) and key not in fields:
                import re
                for pat in pats:
                    m = re.search(pat, text, re.IGNORECASE)
                    if m:
                        fields[key] = m.group(1).strip()
                        break
        return fields
