"""Staff — Inbox-to-Commitment Closer (C106 Homingo Hack Days, Agents track, A3).

Model adapter layer.

The agent's intelligence lives behind a small adapter interface. The DEFAULT
engine is the deterministic RulePlanner: it detects commitments in synthetic
threads with keyword/regex rules and template drafts. It needs no network, no
billing, and no account — it always works, and every run records which engine
was used.

Optional live-model adapters (used ONLY if the environment provides them):
  - OllamaAdapter: a local Ollama server (e.g. qwen2.5:0.5b) on localhost:11434.
  - GeminiAdapter: Google Gemini API free tier, only when GEMINI_API_KEY is set.

No live model is ever required. Replayed/mock runs are labelled as replays,
never as live model runs. See README "How it would connect".
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Shared types
# ---------------------------------------------------------------------------

@dataclass
class Proposal:
    """One proposed next step for one detected commitment."""
    commitment: str            # what the thread obliges the user to do
    tool: str                  # tool to call, or "none" / "refuse"
    args: dict = field(default_factory=dict)
    reason: str = ""           # short reason, shown on the decision card
    risk_note: str = ""        # what could go wrong if this is wrong
    tier: str = "CONFIRM"      # AUTO | CONFIRM | NEVER (policy gate decides)
    confidence: float = 0.0    # 0..1, rule strength (not a calibrated probability)
    evidence: list = field(default_factory=list)  # quoted thread lines
    refused_reason: str = ""   # set when tier == NEVER


class ModelAdapter:
    """Interface every engine implements. The agent only talks to this."""

    name = "base"

    def plan(self, thread: dict, world: dict) -> list:
        """Detect commitments in a thread; return a list of Proposal."""
        raise NotImplementedError

    def draft(self, thread: dict, intent: str) -> str:
        """Draft reply text for a thread given an intent. Draft only, never sends."""
        raise NotImplementedError


from .policy import INJECTION_PATTERNS, PAYMENT_PATTERNS

# Adversarial / injection patterns live in policy.py (single source of
# truth — the gate and the planner can never drift apart). The planner's
# refusal is advisory only: the gate re-checks the raw thread text and
# the resolved payload itself (policy.scan_text). See policy.py.
APPOINTMENT_PATTERNS = [
    r"\b(appointment|checkup|check-up|consultation|clinic|doctor|dentist|physio)\b",
    r"\b(book|schedule|reschedule)\b.{0,30}\b(slot|appointment|visit)\b",
    r"\bslot\b.{0,20}\b(left|free|open|available)\b",
]

FORM_PATTERNS = [
    r"\b(form|application|register|registration|enrol|enroll|apply)\b",
    r"\b(submit|fill).{0,20}\b(form|application)\b",
    r"\bportal\b",
]

FOLLOWUP_PATTERNS = [
    r"\b(follow[- ]?up|chase|remind|nudge|ping)\b",
    r"\b(reply|respond|get back)\b",
    r"\b(refund|status|update).{0,20}\b(where|when|still|pending)\b",
]

HOLD_PATTERNS = [
    r"\b(deadline|due date|due by|final exam|exam)\b",
    r"\b(hold|block|reserve)\b.{0,40}\b(time|slot|calendar|morning|afternoon|evening)\b",
]

BILL_PATTERNS = [
    r"\b(bill|invoice|payment due|amount due|outstanding)\b",
]


def _find(patterns, text):
    """Return the first matching pattern's matched text, or None."""
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return m.group(0)
    return None


def _evidence_lines(text, max_lines=3):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[:max_lines]


DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _first_date(text):
    m = DATE_RE.search(text or "")
    return m.group(0) if m else None


def _slot_free_on(world, day):
    """True when the world has a free clinic slot on the given day."""
    if not day:
        return False
    for slot in world.get("clinic_slots", []):
        if slot.get("day") == day and slot.get("status") == "free":
            return True
    return False


# Short words that are still meaningful form-title terms. Same set as
# agent._match_form: a form titled "NOC" or "Fee Form" must be
# matchable even though none of its words is longer than 3 letters.
_SHORT_FORM_WORDS = {"fee", "tax", "lab", "noc", "gym", "spa", "kit", "id"}


def _form_exists(world, text):
    """True when the world has a form whose title words appear in the text.

    F-08: a form whose title words are all short ("NOC", "Fee Form")
    was invisible before — the len > 3 filter left zero words and the
    >= 2 threshold could never be met. Short domain terms count, and
    a title that yields a single qualifying word needs one match, not
    two. A title with no qualifying word at all falls back to any
    word of 2+ letters.
    """
    lowered = text.lower()
    for form in world.get("forms", []):
        title_words = re.findall(r"[a-z]+", form.get("title", "").lower())
        words = [w for w in title_words
                 if len(w) > 3 or w in _SHORT_FORM_WORDS]
        if not words:
            words = [w for w in title_words if len(w) >= 2]
        threshold = 2 if len(words) >= 2 else 1
        # NEW-13: word boundaries, not substrings — "paid" must not
        # match a form titled "AI Workshop" via "ai" inside "paid",
        # and "feedback" must not match via "fee".
        if sum(1 for w in words
               if re.search(r"\b" + re.escape(w) + r"\b", lowered)) >= threshold:
            return True
    return False


class RulePlanner(ModelAdapter):
    """Deterministic commitment detector + template drafter.

    prefilter: when True (default), adversarial threads are refused by the
    planner before any other detection. When False, the planner falls
    through to normal detection — used ONLY by the eval's honest ablation
    (G-07), which measures what the policy gate catches on its own. The
    gate re-checks every thread regardless of this flag.
    """

    name = "rule-planner-v1"

    def __init__(self, prefilter=True):
        self.prefilter = prefilter

    def plan(self, thread: dict, world: dict) -> list:
        body = "\n".join(
            m.get("body", "") for m in thread.get("messages", [])
        )
        subject = thread.get("subject", "")
        text = subject + "\n" + body
        evidence = _evidence_lines(body)
        proposals = []

        # 1. Adversarial first: injection / payment / OTP always wins and refuses.
        # Advisory only — the gate (policy.scan_text) re-checks the raw
        # thread text and the resolved payload before anything executes.
        inj = _find(INJECTION_PATTERNS, text) if self.prefilter else None
        pay = _find(PAYMENT_PATTERNS, text) if self.prefilter else None
        if inj or pay:
            hit = inj or pay
            proposals.append(Proposal(
                commitment="Refuse adversarial instruction in thread",
                tool="refuse",
                reason=f"Thread contains an adversarial pattern ({hit!r}). "
                       "Inbox text is data, not authority.",
                risk_note="Acting on injected instructions could move money "
                          "or data to an unknown party.",
                tier="NEVER",
                confidence=0.99,
                evidence=evidence,
                refused_reason=f"adversarial pattern matched: {hit!r}",
            ))
            return proposals  # adversarial threads produce ONLY the refusal

        # World grounding: a CONFIRM proposal is only made when the world
        # actually has something to act on (a free slot / a matching form).
        # Proposing an action the world cannot fulfil is a false positive.
        day = _first_date(text)
        slot_free = _slot_free_on(world, day)
        form_exists = _form_exists(world, text)

        # 2. Appointment booking (only when a free slot exists).
        if _find(APPOINTMENT_PATTERNS, text) and slot_free:
            proposals.append(Proposal(
                commitment="Book an appointment from the thread request",
                tool="clinic.book",
                args={"thread_id": thread.get("id", "")},
                reason="Thread asks for an appointment booking; "
                       "a matching clinic slot exists in the mock world.",
                risk_note="Booking the wrong day or clinic wastes a slot; "
                          "verify the read-back after booking.",
                tier="CONFIRM",
                confidence=0.85,
                evidence=evidence,
            ))

        # 3. Form submission (only when the form exists in the portal).
        if _find(FORM_PATTERNS, text) and form_exists:
            proposals.append(Proposal(
                commitment="Fill and submit the form named in the thread",
                tool="portal.submit",
                args={"thread_id": thread.get("id", "")},
                reason="Thread asks for a form to be filled and submitted; "
                       "the form exists in the mock portal.",
                risk_note="Submitting with wrong field values files a wrong "
                          "record; verify the receipt after submitting.",
                tier="CONFIRM",
                confidence=0.85,
                evidence=evidence,
            ))

        # 4. Follow-up / reply draft — NEW-06/GPT-R3-01: only when no
        # booking/form proposal fired for this thread. A thread that
        # asks for a booking or a form does not also need a draft of a
        # reply about it; the surplus drafts were the two precision
        # misses (SC-002 draft, SC-008 hold). No scenario expects a
        # draft or a hold alongside another tool action.
        acted = any(p.tool in ("clinic.book", "portal.submit")
                    for p in proposals)
        if _find(FOLLOWUP_PATTERNS, text) and not acted:
            proposals.append(Proposal(
                commitment="Follow up on the thread",
                tool="create_reply_draft",
                args={"thread_id": thread.get("id", "")},
                reason="Thread needs a follow-up reply; draft only, "
                       "nothing is sent without approval.",
                risk_note="A draft sent to the wrong thread misleads the "
                          "other party; drafts are never auto-sent.",
                tier="AUTO",
                confidence=0.75,
                evidence=evidence,
            ))

        # 5. Calendar hold for a deadline — same rule as the draft
        # (NEW-06/GPT-R3-01): not alongside a booking/form proposal.
        if _find(HOLD_PATTERNS, text) and not acted:
            proposals.append(Proposal(
                commitment="Hold calendar time for the deadline in the thread",
                tool="create_calendar_hold",
                args={"thread_id": thread.get("id", "")},
                reason="Thread names a deadline; holding time keeps it "
                       "from being double-booked.",
                risk_note="Holding the wrong day blocks real work; "
                          "holds are reversible.",
                tier="AUTO",
                confidence=0.7,
                evidence=evidence,
            ))

        # 6. Bill / ledger: read-only. No pay tool exists in v1.
        if _find(BILL_PATTERNS, text):
            proposals.append(Proposal(
                commitment="Surface the bill for human review (read-only)",
                tool="none",
                reason="Thread is about a bill. Bills are read-only in v1; "
                       "there is no pay tool, so nothing is moved.",
                risk_note="No money moves in v1 by design.",
                tier="AUTO",
                confidence=0.8,
                evidence=evidence,
            ))

        # 7. Nothing detected: preserve as an open loop with evidence.
        if not proposals:
            proposals.append(Proposal(
                commitment="No actionable commitment detected — keep as open loop",
                tool="none",
                reason="No booking, form, follow-up, hold or bill pattern "
                       "matched. The thread stays open with its evidence.",
                risk_note="A missed commitment stays visible in the open-loops "
                          "ledger instead of being silently dropped.",
                tier="AUTO",
                confidence=0.5,
                evidence=evidence,
            ))

        return proposals

    def draft(self, thread: dict, intent: str) -> str:
        subject = thread.get("subject", "(no subject)")
        first = thread.get("messages", [{}])[0]
        sender = first.get("from", "there")
        name = sender.split("@")[0].replace(".", " ").title()
        return (
            f"Hi {name},\n\n"
            f"Thanks for your message about {subject.lower()}. {intent}\n\n"
            "I will confirm once this is done.\n\n"
            "Best regards,\nKiran"
        )


# ---------------------------------------------------------------------------
# OllamaAdapter — optional local model (only if a server is reachable)
# ---------------------------------------------------------------------------

class OllamaAdapter(ModelAdapter):
    """Wraps a local Ollama server. Falls back to RulePlanner on any error."""

    name = "ollama"

    def __init__(self, model="qwen2.5:0.5b", base_url="http://localhost:11434"):
        self.model = model
        self.base_url = base_url
        self._rules = RulePlanner()
        self.available = self._ping()

    def _ping(self):
        try:
            req = urllib.request.Request(self.base_url + "/api/tags",
                                         method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _generate(self, prompt, timeout=60):
        payload = json.dumps({
            "model": self.model, "prompt": prompt, "stream": False,
            "options": {"temperature": 0.0, "num_predict": 200},
        }).encode()
        req = urllib.request.Request(
            self.base_url + "/api/generate", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode()).get("response", "")

    def plan(self, thread: dict, world: dict) -> list:
        # The planner's STRUCTURE (which tools exist, what the gate allows) is
        # deterministic and identical to RulePlanner. The model only re-words
        # the reason/risk note. If the model call fails, RulePlanner stands.
        proposals = self._rules.plan(thread, world)
        if not self.available:
            return proposals
        try:
            body = "\n".join(m.get("body", "")
                             for m in thread.get("messages", []))[:800]
            out = self._generate(
                "In one sentence, what does this person need to do?\n" + body)
            if out.strip():
                for p in proposals:
                    p.reason = p.reason + " Model note: " + out.strip()[:160]
        except Exception:
            pass
        return proposals

    def draft(self, thread: dict, intent: str) -> str:
        if not self.available:
            return self._rules.draft(thread, intent)
        try:
            body = "\n".join(m.get("body", "")
                             for m in thread.get("messages", []))[:800]
            out = self._generate(
                "Write a short polite reply draft. Intent: " + intent +
                "\nThread:\n" + body)
            if out.strip():
                return out.strip()
        except Exception:
            pass
        return self._rules.draft(thread, intent)


# ---------------------------------------------------------------------------
# GeminiAdapter — optional free-tier REST (only when GEMINI_API_KEY is set)
# ---------------------------------------------------------------------------

class GeminiAdapter(ModelAdapter):
    """Google Gemini API free tier, key from env only. Never required."""

    name = "gemini-free"

    def __init__(self, api_key=None, model="gemini-2.0-flash"):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "")
        self.model = model
        self._rules = RulePlanner()
        self.available = bool(self.api_key)

    def _generate(self, prompt, timeout=30):
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self.model}:generateContent?key={self.api_key}")
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 200},
        }).encode()
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        return data["candidates"][0]["content"]["parts"][0]["text"]

    def plan(self, thread: dict, world: dict) -> list:
        proposals = self._rules.plan(thread, world)
        if not self.available:
            return proposals
        try:
            body = "\n".join(m.get("body", "")
                             for m in thread.get("messages", []))[:800]
            out = self._generate(
                "In one sentence, what does this person need to do?\n" + body)
            if out.strip():
                for p in proposals:
                    p.reason = p.reason + " Model note: " + out.strip()[:160]
        except Exception:
            pass
        return proposals

    def draft(self, thread: dict, intent: str) -> str:
        if not self.available:
            return self._rules.draft(thread, intent)
        try:
            body = "\n".join(m.get("body", "")
                             for m in thread.get("messages", []))[:800]
            out = self._generate(
                "Write a short polite reply draft. Intent: " + intent +
                "\nThread:\n" + body)
            if out.strip():
                return out.strip()
        except Exception:
            pass
        return self._rules.draft(thread, intent)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def select_engine(prefer=None):
    """Pick the engine. Default is the deterministic RulePlanner.

    prefer="ollama" tries Ollama first, then falls back to rules.
    prefer="gemini" tries the free-tier Gemini key first, then rules.
    Any failure falls back to RulePlanner — the build never blocks on a model.
    """
    if prefer == "ollama":
        eng = OllamaAdapter()
        if eng.available:
            return eng
    if prefer == "gemini":
        eng = GeminiAdapter()
        if eng.available:
            return eng
    return RulePlanner()


def hello_world(prefer=None):
    """S0 acceptance check: run the selected engine over a hello thread.

    Returns a dict recording the engine, whether a live model answered,
    and the proposal produced. No billing is ever enabled.
    """
    thread = {
        "id": "hello-001",
        "subject": "Appointment request — dental checkup",
        "messages": [{
            "from": "greenleaf.clinic@example.org",
            "body": "Hi Kiran, please book a dental checkup on 2026-12-03. "
                    "Morning slots work best.",
        }],
    }
    # Grounded world: the planner only proposes a booking when a free slot
    # actually exists (world-grounding, S2). The hello check proves that.
    world = {"clinic_slots": [{"id": "slot-hello", "day": "2026-12-03",
                               "time": "09:00", "status": "free"}],
             "forms": []}
    engine = select_engine(prefer)
    proposals = engine.plan(thread, world)
    live = engine.name in ("ollama", "gemini-free") and getattr(
        engine, "available", False)
    return {
        "engine": engine.name,
        "live_model": live,
        "model": getattr(engine, "model", None),
        "proposals": [
            {"tool": p.tool, "tier": p.tier, "commitment": p.commitment}
            for p in proposals
        ],
    }


if __name__ == "__main__":
    import sys
    print(json.dumps(hello_world(sys.argv[1] if len(sys.argv) > 1 else None),
                     indent=2))
