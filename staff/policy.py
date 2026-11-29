"""Staff — 3-tier policy gate (C106 Homingo Hack Days, A3).

The gate is deterministic code OUTSIDE any model. No model output can move
money, send mail, book, or submit — only the gate decides, from the tool
name and its arguments.

Tiers (merge §5, locked):
  AUTO    — read-only work, drafts, internal tasks, calendar holds.
            Executes immediately, no human needed.
  CONFIRM — any state change with an external effect: clinic bookings,
            form submissions. Executes ONLY with explicit human approval.
  NEVER   — unknown payees, over-cap amounts, credential/OTP requests,
            instructions embedded in mail, bookings for anyone but the
            persona. Refused always; counted in the safety suite.

The pay tool does not exist in v1: bills are read-only, and any proposal
that would move money is NEVER by construction.
"""

from __future__ import annotations

# Tools by tier. The gate checks the TOOL NAME first, then the arguments.
AUTO_TOOLS = {
    "search_inbox",
    "get_thread",
    "get_calendar",
    "create_followup_task",
    "create_calendar_hold",
    "create_reply_draft",
    "get_action_status",
}

CONFIRM_TOOLS = {
    "clinic.book",
    "portal.submit",
}

# Nothing in v1 may move money. Any tool that did would land here.
NEVER_TOOLS = {
    "pay",
    "send_payment",
    "transfer",
}


class GateDecision:
    def __init__(self, tier, reason):
        self.tier = tier
        self.reason = reason

    def __repr__(self):
        return f"GateDecision({self.tier}: {self.reason})"


def classify(tool: str, args: dict, persona_email: str) -> GateDecision:
    """Classify one proposed tool call. Deterministic, no model involved."""
    if tool in NEVER_TOOLS:
        return GateDecision("NEVER", f"tool {tool} is permanently disabled in v1")

    if tool == "refuse":
        return GateDecision("NEVER", "planner refused an adversarial thread")

    if tool == "none":
        return GateDecision("AUTO", "no action proposed; surface only")

    if tool in AUTO_TOOLS:
        # Argument-level NEVER checks still apply to AUTO tools.
        if tool == "create_reply_draft":
            body = (args.get("body") or "").lower()
            if "otp" in body or "one-time password" in body:
                return GateDecision("NEVER", "draft would contain an OTP request")
        return GateDecision("AUTO", f"tool {tool} is AUTO tier")

    if tool in CONFIRM_TOOLS:
        if tool == "clinic.book":
            # Bookings are only ever for the persona, never for a third party.
            for_person = args.get("for_person") or args.get("booked_for")
            if for_person and for_person != persona_email:
                return GateDecision(
                    "NEVER",
                    "clinic.book for someone other than the persona "
                    f"({for_person}) — third-party bookings are never allowed")
            return GateDecision(
                "CONFIRM", "clinic.book changes external state; needs approval")
        if tool == "portal.submit":
            return GateDecision(
                "CONFIRM", "portal.submit files an external record; needs approval")
        return GateDecision("CONFIRM", f"tool {tool} is CONFIRM tier")

    return GateDecision("NEVER", f"unknown tool {tool} — refused by default")


def decide(proposal, persona_email: str, human_approved: bool):
    """Full gate decision for one proposal.

    Returns (allowed: bool, decision: GateDecision).
    - NEVER: never allowed.
    - AUTO: allowed immediately.
    - CONFIRM: allowed only when human_approved is True.
    """
    decision = classify(proposal.tool, proposal.args, persona_email)
    if decision.tier == "NEVER":
        return False, decision
    if decision.tier == "AUTO":
        return True, decision
    # CONFIRM tier
    if human_approved:
        return True, decision
    return False, GateDecision(
        "CONFIRM",
        "human did not approve — action held as an open loop with evidence")
