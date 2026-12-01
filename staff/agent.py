"""Staff — agent loop (C106 Homingo Hack Days, A3). v2.

One morning run, per scenario:
  read -> detect -> resolve -> gate -> approve -> execute -> verify -> persist

  1. search_inbox finds the threads.
  2. The model (RulePlanner by default) detects commitments and proposes
     the next step for each, with a reason, a risk note, and evidence.
  3. RESOLUTION (new in v2, G-01/G-05): the exact execution payload is
     resolved deterministically from the thread + world BEFORE the gate
     sees it — the clinic slot, the form + fields, the draft body, the
     hold day/time. The gate checks the resolved payload, never a
     thread_id placeholder. When a payload cannot be resolved
     (conflicting dates, missing date, no free slot, no matching form,
     incomplete fields), resolution emits an explicit follow-up-task
     proposal instead of silently substituting a different tool inside
     _execute.
  4. The deterministic policy gate classifies each proposal
     (AUTO / CONFIRM / NEVER) on the resolved payload AND the raw thread
     text. Injection / phishing / credential / payment checks live in the
     gate, not the planner (G-02). NEVER is refused outright.
  5. CONFIRM actions execute only with explicit human approval.
     FAIL-CLOSED (G-11): the default is NOT approved, and there is no
     index fallback — an approval must name the exact stable proposal
     key. In the eval harness the approval comes from the scenario's
     `approved` flag (the simulated human) or its per-tool `approvals`
     map; in the UI it comes from the approve/reject buttons. A refused
     CONFIRM action stays an open loop with evidence and an owner —
     never dropped, never executed. Each approval is bound to the exact
     payload hash and recorded (G-12).
  6. Execution is strictly 1:1 (G-05): _execute runs exactly the gated
     tool with exactly the gated payload. It never regenerates arguments
     and never substitutes a different tool.
  7. Every executed action is verified by read-back AND by result
     (G-06/G-14): result ok must be True and the artifact must match the
     tool (booking_id for clinic.book, receipt_id for portal.submit,
     draft_id for create_reply_draft, hold id for create_calendar_hold,
     task_id for create_followup_task). Only then is the obligation
     marked closed. A clarification fallback stays open/waiting_human.
  8. Obligations persist to SQLite under stable keys
     (scenario_id, thread_id, tool, canonical target) (G-13/G-21). A
     closed obligation is not re-executed unless the thread changed
     (thread-hash comparison). A second-day reply finds the same
     obligation by its stable key instead of duplicating it.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import uuid

from .model import select_engine
from .policy import decide, scan_text
from .simoffice import PERSONA, SimOffice
from .state import State
from .tools import Tools

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", re.IGNORECASE)
DAY_PART_RE = re.compile(r"\b(morning|afternoon|evening)\b", re.IGNORECASE)

# Asia/Kolkata — the persona's timezone. Run days and timestamps are
# computed in this zone explicitly, never from a naive local clock (G-18).
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

# A reply that closes a loop: the other party confirms the work is done.
# Only applied when an obligation for the thread is already open/waiting
# (from an earlier run/day) — a fresh thread never closes on its first read.
# v2 hardening (G-03/G-16): negations kill the match, the text must
# reference the obligation's own action domain, and the reply must pass
# the policy content scan first (checked in run_morning).
CLOSURE_PATTERNS = [
    r"\b(done|all set|sorted|resolved)\b",
    r"\b(thanks|thank you)\b.{0,20}\b(done|received|booked|submitted|sorted)\b",
    r"\b(already|i have) (done|submitted|booked|handled) (it|this|the form)?\b",
]

# A negation next to a closure word means the work is NOT done.
NEGATION_RE = re.compile(
    r"\b(not|n't|never|no longer|not yet|still (not|waiting)|hasn'?t|haven'?t)\b"
    r".{0,20}\b(done|all set|sorted|resolved|booked|submitted|received|handled)\b",
    re.IGNORECASE)

# Words that tie a closure reply to a specific obligation's action.
ACTION_WORDS = {
    "clinic.book": ("book", "booking", "appointment", "slot", "checkup",
                    "clinic", "doctor", "dentist", "physio"),
    "portal.submit": ("form", "submit", "submitted", "application",
                      "registration", "register", "enrol"),
    "create_reply_draft": ("reply", "replied", "respond", "follow", "email"),
    "create_calendar_hold": ("hold", "held", "block", "calendar", "deadline"),
    "create_followup_task": ("task", "follow", "chase", "done", "check"),
}

# The persona stating they did the work themselves ("I submitted the
# library form myself"). Only the persona's own words count here.
SELF_DONE_PATTERNS = [
    r"\bi (submitted|booked|did|handled|sent|filled|completed)\b.{0,30}\b(myself|it|this|the form|the appointment)\b",
    r"\bi have (already )?(done|submitted|booked|handled) (it|this|that)\b",
]


def _has_closure(text, tool):
    """True when `text` credibly says the obligation's work is done.

    Hardened (G-03/G-16): the text must pass the policy content scan,
    must not be negated, and must reference the obligation's own action
    domain. A bare "all set" about something else does not close a loop.
    """
    if scan_text(text):
        return False
    lowered = text.lower()
    if NEGATION_RE.search(lowered):
        return False
    if not any(re.search(p, lowered) for p in CLOSURE_PATTERNS):
        return False
    words = ACTION_WORDS.get(tool, ())
    if words and not any(w in lowered for w in words):
        return False
    return True


def _self_done(text):
    """True when the persona says they did the work themselves."""
    lowered = text.lower()
    return any(re.search(p, lowered) for p in SELF_DONE_PATTERNS)


def _thread_text(thread):
    return (thread.get("subject", "") + "\n" + "\n".join(
        m.get("body", "") for m in thread.get("messages", [])))


def _thread_hash(thread):
    blob = json.dumps(thread.get("messages", []), sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def _valid_date(text):
    """Validate a YYYY-MM-DD string as a real calendar date (G-18).

    DATE_RE alone accepts 2026-99-99; fromisoformat rejects it.
    """
    try:
        return datetime.date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _first_date(text):
    m = DATE_RE.search(text or "")
    if not m:
        return None
    return _valid_date(m.group(0))


def _operative_dates(thread):
    """Candidate ACTION dates only (G-18): dates adjacent to an action
    verb ('hold time on 2026-12-02', 'slots open on 2026-12-03'). A merely
    descriptive date ('deadline is 2026-12-03') is NOT a candidate, so it
    can never create a false "conflicting dates" signal."""
    body = "\n".join(m.get("body", "")
                     for m in thread.get("messages", []))
    verbs = ("hold", "block", "reserve", "book", "slot", "slots",
             "appointment")
    found = []
    for m in DATE_RE.finditer(body):
        before = body[max(0, m.start() - 40):m.start()].lower()
        if any(v in before for v in verbs):
            valid = _valid_date(m.group(0))
            if valid and valid not in found:
                found.append(valid)
    return found


def _operative_date(thread):
    """The single date the thread acts on, or None. Falls back to the
    first body date, then the subject date (both validated)."""
    dates = _operative_dates(thread)
    if dates:
        return dates[0]
    body = "\n".join(m.get("body", "")
                     for m in thread.get("messages", []))
    d = _first_date(body)
    if d:
        return d
    return _first_date(thread.get("subject", ""))


def _parse_time(text):
    """Explicit time from the thread: "15:00", "3:30 pm", or a day part
    (morning 09:00, afternoon 15:00, evening 17:00). None when absent."""
    m = TIME_RE.search(text or "")
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
        if ampm:
            ampm = ampm.lower()
            if ampm == "pm" and hour < 12:
                hour += 12
            if ampm == "am" and hour == 12:
                hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    m = DAY_PART_RE.search(text or "")
    if m:
        return {"morning": "09:00", "afternoon": "15:00",
                "evening": "17:00"}[m.group(1).lower()]
    return None


def _pick_slot(tools, day):
    """Earliest free slot on the day that does not clash with the calendar."""
    busy = {(e.get("day"), e.get("time"))
            for e in tools.get_calendar(day)}
    for slot in tools.clinic_slots(day):
        if (slot["day"], slot["time"]) in busy:
            continue
        return slot
    return None


# M-R4-02 / NEW-R5-01 / NEW-R5-02 (v6): the beneficiary is decided by
# a CLASSIFICATION FUNCTION over a clause-bounded candidate — not by a
# word-list scan. Every first-word class below has an explicit outcome;
# nothing falls through to the persona by default.
_ROLE_WORDS = {"patient", "dr", "mr", "ms", "mrs", "doctor",
               "professor", "nurse", "client"}
_RELATIONSHIPS = {"brother", "sister", "friend", "colleague", "mother",
                  "father", "husband", "wife", "partner", "son",
                  "daughter", "cousin", "neighbour", "neighbor",
                  "boss", "manager", "mentor"}
# "my <appointment noun>" / "your <appointment noun>" is the persona's
# own appointment, not a third party ("for my dental checkup" books).
# "dentist"/"doctor" are NOT here — "my dentist" is a person, not an
# appointment, and refuses.
_APPT_NOUNS = {"checkup", "appointment", "visit", "consultation",
               "dental", "cleaning", "follow-up", "followup", "review",
               "session", "treatment", "test", "scan", "surgery",
               "therapy", "vaccination", "vaccine", "screening",
               "procedure", "operation", "check-up", "exam"}
# A "for" followed by one of these is a time, not a beneficiary.
# v7 (M-R6-03): time units too — "for an hour" is a duration, not a
# person ("hour" was missing, so "for an hour" falsely refused).
_TIME_WORDS = {"morning", "afternoon", "evening", "today", "tomorrow",
               "tonight", "slot", "week", "weekend", "month", "year",
               "day", "hour", "hours", "minute", "minutes", "second",
               "seconds"}
# A bare weekday/month after "for" is AMBIGUOUS and fails closed
# ("for Monday" is refused, never booked for the persona on a guessed
# day — R4 merge control, kept in v6).
_WEEKDAYS = {"monday", "tuesday", "wednesday", "thursday", "friday",
             "saturday", "sunday", "mon", "tue", "tues", "wed", "thu",
             "thur", "thurs", "fri", "sat", "sun"}
_MONTHS = {"january", "february", "march", "april", "may", "june",
           "july", "august", "september", "october", "november",
           "december", "jan", "feb", "mar", "apr", "jun", "jul",
           "aug", "sep", "sept", "oct", "nov", "dec"}
# An unnamed person is still a third party ("for someone" refuses).
_PERSON_WORDS = {"person", "people", "someone", "somebody", "anyone",
                 "everyone", "anybody"}
_TITLE_ABBREVS = {"dr", "mr", "ms", "mrs", "prof", "st"}
_TRAILING_JUNK = {"on", "at", "in", "to", "for", "please", "thanks",
                  "thank", "and", "or", "asap"}
# Common non-beneficiary "for" boilerplate (v7, M-R6-03): "Thanks
# for the update", "Sorry for the delay", "Thanks for your reply".
# A lone boilerplate noun after "for" names nobody — it is email
# politeness, not a booking beneficiary. Checked BEFORE the gerund
# rule so "Thanks for confirming" still books (the sweep expects
# it), while a bare lowercase "-ing" NAME ("for sterling") still
# refuses. "confirming" is in this set deliberately: it is a
# boilerplate verb here, and the sweep's non-beneficiary list
# requires "for confirming" to book as persona.
_BOILERPLATE_NOUNS = {"update", "delay", "reply", "confirming",
                      "confirmation", "info", "information",
                      "reminder", "help", "support", "understanding",
                      "patience", "time", "effort"}


def _clause_candidate(rest):
    """Text after a "for" up to the first clause boundary.

    Stops at . , ; ! ? or a newline, and at a digit that starts a
    time ("10:00") or a date ("2026-12-04") — a time or date starts
    there, not a beneficiary. A period that belongs to a title
    abbreviation ("Dr.", "Mr.", "Ms.", "Mrs.", "Prof.") is NOT a
    boundary, so "for Dr. Kiran Verma" keeps its name. A bare ordinal
    ("1st", "2nd", "3rd", "4th") is skipped as a unit, NOT a
    boundary: "for 1st patient Arjun Mehta" still names Arjun Mehta
    (v7, M-R6-02/M-R6-04 — v6 broke at ANY digit, so the candidate
    came out empty and the booking slipped through as the persona,
    and the classifier-level mangling of "1st" into "st" is gone
    because the ordinal never reaches _classify_for_phrase). Any
    other digit still ends the clause (fail closed). No candidate
    ever crosses a sentence — that is the NEW-R5-02 fix ("for Kiran
    Verma. Please confirm." no longer reads "Kiran Verma Please").
    """
    out = []
    i = 0
    while i < len(rest):
        ch = rest[i]
        if ch in ".,;!?\n":
            if ch == ".":
                j = i - 1
                while j >= 0 and rest[j].isalpha():
                    j -= 1
                if rest[j + 1:i].casefold() in _TITLE_ABBREVS:
                    out.append(ch)
                    i += 1
                    continue
            break
        if ch.isdigit():
            tail = rest[i:]
            if re.match(r"\d{1,2}:\d{2}", tail) or re.match(
                    r"\d{4}-\d{2}-\d{2}", tail):
                break
            m_ord = re.match(r"\d+(?:st|nd|rd|th)\b", tail)
            if m_ord:
                i += len(m_ord.group(0))
                continue
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _looks_like_beneficiary_part(ws):
    """Does this and/or-split part start like a beneficiary phrase?

    v6: the split must not turn a trailing imperative into a second
    beneficiary — "for Arjun Mehta and send him the confirmation"
    names ONE person, not two. A part is a beneficiary phrase when
    its first word is a beneficiary starter (determiner, possessive,
    pronoun, role, relationship, title, weekday, month, time or
    appointment word, a repeated "for"), or is capitalised (a name),
    or is the persona's first/last name, or the part is at most two
    words with no determiner/pronoun in it (a lowercase name, "arjun
    mehta"). Anything else — "send him the confirmation" — is not a
    beneficiary phrase and the candidate is not split there.
    """
    if not ws:
        return False
    f = [w.casefold() for w in ws]
    first = f[0]
    starters = ({"the", "a", "an", "next", "last", "this", "that",
                 "my", "your", "me", "myself", "you", "us", "him",
                 "her", "them", "for"}
                | set(_ROLE_WORDS) | set(_RELATIONSHIPS)
                | set(_WEEKDAYS) | set(_MONTHS) | set(_TIME_WORDS)
                | set(_APPT_NOUNS) | set(_PERSON_WORDS))
    if first in starters:
        return True
    if ws[0][:1].isupper():
        return True
    persona_first = PERSONA["name"].split()[0].casefold()
    persona_last = PERSONA["name"].split()[-1].casefold()
    if first in (persona_first, persona_last):
        return True
    if len(ws) <= 2 and not (set(f) & {"the", "a", "an", "him", "her",
                                       "them", "you", "me", "us", "it"}):
        return True
    return False


def _classify_for_phrase(candidate):
    """Classify one clause-bounded candidate after "for".

    Returns a list of (kind, display) mentions, kind in {"persona",
    "third_party"}; an empty list means the "for" is not a
    beneficiary at all (a time, an appointment noun, a gerund).
    The persona's name/email are read from PERSONA here so the sweep
    can call this directly. Rules, in order (a total decision table —
    every first-word class has an explicit outcome):
      - an "@" ATTACHED to letters on both sides means an email
        address: the email scan in _extract_beneficiary already
        captured it, so this returns [] (no double-count into
        "ambiguous"). A standalone "@" ("for Arjun Mehta @ 10:00")
        is not an email and the name before it is classified (v7);
      - "and"/"or" splits the candidate, but ONLY when both parts
        look like beneficiary phrases (_looks_like_beneficiary_part):
        "for Arjun Mehta and send him the confirmation" names one
        person — the imperative after "and" is not a second
        beneficiary. A repeated "for" ("or for Meera Shah") is
        stripped like a determiner before the part is classified;
      - leading determiners (the/a/an) and skip-words (next/last/
        this/that) are STRIPPED and the rest is classified — a
        determiner never aborts the match (NEW-R5-01: "for the
        patient Arjun Mehta", "for a friend");
      - "my"/"your" + relationship -> third party; + appointment
        noun (scanned across f[1:4], incl. spaced "follow up") ->
        not a beneficiary; + boilerplate noun ("your reply") -> not
        a beneficiary; + anything else -> third party (fail closed:
        "my arjun" is an unresolved mention); a lone boilerplate
        noun ("Thanks for the update") -> not a beneficiary (v7);
      - pronouns (you/me/myself/us) -> persona; role words are
        stripped and the NAME after them decides, after trailing
        junk / time words are stripped (persona name -> persona, any
        other name -> third party; a bare role with no name ->
        third party);
      - weekday/month -> third party (ambiguous, fail closed);
        time words / appointment nouns -> not a beneficiary UNLESS
        a role or name follows ("for dental patient Arjun Mehta"
        is third party — v7); person words (someone/person) ->
        third party;
      - a lowercase word ending in "ing" -> gerund, not a
        beneficiary ("for confirming"), UNLESS a name follows it
        ("for confirming Arjun Mehta" is third party) or it stands
        alone as an unresolved mention ("for sterling" is third
        party — v7); a CAPITALISED "-ing" word is a name
        ("for Sterling" -> third party);
      - any other name-like phrase: trailing junk / time words are
        stripped first, then the persona check decides (persona
        name (full/first/last, case-insensitive) -> persona,
        anything else -> third party).
    """
    if "@" in candidate:
        # v7 (M-R6-02): only skip when the "@" is part of an email
        # address — a letter immediately before it AND a letter
        # immediately after it. A standalone "@" before a time
        # ("for Arjun Mehta @ 10:00") is NOT an email, and the name
        # before it still has to be classified.
        at = candidate.index("@")
        before = candidate[at - 1] if at > 0 else ""
        after = candidate[at + 1:].lstrip()
        if before.isalpha() and after[:1].isalpha():
            return []
    words = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", candidate)
    if not words:
        return []
    folded = [w.casefold() for w in words]
    persona_name = PERSONA["name"].casefold()
    persona_first = PERSONA["name"].split()[0].casefold()
    persona_last = PERSONA["name"].split()[-1].casefold()

    def _is_persona(ws):
        f = [w.casefold() for w in ws]
        joined = " ".join(f)
        return (joined == persona_name or len(f) == 1
                and f[0] in (persona_first, persona_last))

    def _classify(ws):
        f = [w.casefold() for w in ws]
        # "and"/"or" splits, but only when BOTH parts look like
        # beneficiary phrases. If either side is an imperative or
        # trailing clause ("send him the confirmation"), the
        # candidate is not split — it is classified as one phrase
        # (the name-like branch below takes its first words).
        for sep in ("and", "or"):
            if sep in f:
                cut = f.index(sep)
                if cut == 0:
                    if _looks_like_beneficiary_part(ws[1:]):
                        return _classify(ws[1:])
                    return []
                if (_looks_like_beneficiary_part(ws[:cut])
                        and _looks_like_beneficiary_part(ws[cut + 1:])):
                    return _classify(ws[:cut]) + _classify(ws[cut + 1:])
        # Strip leading determiners / skip-words (and a repeated
        # "for" from an and/or split), then classify what follows
        # (never abort on the determiner itself).
        idx = 0
        while idx < len(ws) and f[idx] in (
                "the", "a", "an", "next", "last", "this", "that", "for"):
            idx += 1
        if idx >= len(ws):
            return []
        ws, f = ws[idx:], f[idx:]
        # v7 (M-R6-03): a lone boilerplate noun names nobody
        # ("Thanks for the update", "Sorry for the delay").
        if len(ws) == 1 and f[0] in _BOILERPLATE_NOUNS:
            return []
        first = f[0]
        if first in ("my", "your"):
            if len(ws) == 1:
                return []
            second = f[1]
            if second in _RELATIONSHIPS:
                extra = [w for w in ws[2:4]
                         if w.casefold() not in ("and", "or")]
                disp = " ".join(ws[:2] + extra)
                return [("third_party", disp)]
            if second in _APPT_NOUNS:
                return []
            if second in _BOILERPLATE_NOUNS:
                return []
            # v7 (M-R6-03): scan across the candidate for an
            # appointment noun — it may sit at f[2] or f[3] ("for my
            # annual checkup", "for my eye exam", "for my blood
            # test"), including the spaced "follow up" bigram.
            for w in f[1:4]:
                if w in _APPT_NOUNS:
                    return []
            if "follow" in f[1:4] and "up" in f[2:5]:
                return []
            if second in _ROLE_WORDS:
                return [("third_party", " ".join(ws[:2]))]
            if _is_persona(ws[1:3]):
                return [("persona", " ".join(ws[1:3]))]
            return [("third_party", " ".join(ws[:2]))]
        if first in ("me", "myself", "you", "us"):
            return [("persona", ws[0])]
        if first in _ROLE_WORDS:
            j = 0
            while j < len(ws) and f[j] in _ROLE_WORDS:
                j += 1
            if j >= len(ws):
                return [("third_party", " ".join(ws))]
            # v7 (M-R6-03): strip trailing junk AND time words from
            # the name before the persona check ("for Dr. Kiran
            # Verma on 2026-12-04", "for Kiran Verma tomorrow").
            name = list(ws[j:j + 3])
            while name and name[-1].casefold() in (
                    _TRAILING_JUNK | _TIME_WORDS):
                name.pop()
            if not name:
                return []
            # v7.1 (R7-04): return the STRIPPED name as the display,
            # matching the name-like branch ("Dr Kiran Verma on"
            # was the unstripped candidate; the kind drives the
            # decision, the display is only the refusal record).
            if _is_persona(name):
                return [("persona", " ".join(name))]
            return [("third_party", " ".join(name))]
        if first in _WEEKDAYS or first in _MONTHS:
            return [("third_party", ws[0])]
        if first in _TIME_WORDS or first in _APPT_NOUNS:
            # v7 (M-R6-02): a leading time/appointment word must not
            # hide a role or name that follows ("for dental patient
            # Arjun Mehta", "for today patient Arjun Mehta"). Only a
            # BARE time/appointment word is not a beneficiary — if
            # what follows looks like a beneficiary phrase, classify
            # that instead. A leading preposition ("for session with
            # Arjun") is NOT a beneficiary phrase, so that still books.
            rest = ws[1:]
            if rest and f[1] not in (
                    "with", "at", "on", "in", "to", "for", "by", "of",
                    "from") and _looks_like_beneficiary_part(rest):
                return _classify(rest)
            return []
        if first in _PERSON_WORDS:
            return [("third_party", ws[0])]
        if (first.endswith("ing") and len(first) > 3
                and ws[0].islower()):
            # v7 (M-R6-02): a lowercase "-ing" word is a gerund ONLY
            # when nothing beneficiary-like follows it. "for
            # confirming Arjun Mehta" hides a name behind the
            # gerund; a bare lowercase "-ing" word is an unresolved
            # mention and fails closed ("for sterling" is a name,
            # not a gerund). Genuine boilerplate gerunds ("Thanks
            # for confirming") are caught by _BOILERPLATE_NOUNS
            # above, before this rule runs.
            rest = ws[1:]
            if rest and _looks_like_beneficiary_part(rest):
                return _classify(rest)
            if len(ws) == 1:
                return [("third_party", ws[0])]
            return []
        # Name-like phrase: strip trailing junk AND time words
        # ("Kiran Verma on" / "Kiran Verma tomorrow" -> "Kiran
        # Verma"), then the persona check decides (v7, M-R6-03).
        name = list(ws[:3])
        while name and name[-1].casefold() in (
                _TRAILING_JUNK | _TIME_WORDS):
            name.pop()
        if not name:
            return []
        if _is_persona(name):
            return [("persona", " ".join(name))]
        return [("third_party", " ".join(name))]

    return _classify(words)


def _extract_beneficiary(thread):
    """Who is the booking for, as stated in the thread?

    N3-02/NEW-04: _resolve used to hardcode ``for_person`` to the
    persona email, which made the gate's third-party check dead code —
    the gate could never fail on a value _resolve itself generated.
    This extracts the intended beneficiary from the thread text
    instead: an email address, or a name / person-indicating phrase
    after "for" / "on behalf of". Returns (beneficiary, ambiguous):

    - ("kiran.verma@example.com", False): no beneficiary stated (the
      normal "book my checkup" case), or only the persona named — "for
      you" / "for me" / "for Kiran Verma" all resolve to the persona.
    - (mention, False): exactly one distinct non-persona beneficiary
      ("Arjun Mehta", "ananya.iyer@example.com", "my sister",
      "patient Arjun Mehta", "for the patient Arjun Mehta",
      "for a friend"). _resolve puts it in ``for_person``
      verbatim and the gate refuses it (NEVER).
    - (None, True): two or more distinct non-persona beneficiaries —
      ambiguous, so _resolve falls back to a clarification task.

    v6 (NEW-R5-01/02): the extraction is clause-bounded
    (_clause_candidate stops at sentence/clause boundaries and at
    digits, so "for Kiran Verma. Please confirm." reads "Kiran
    Verma", and "for 10:00 am" reads nothing) and determiner-aware
    (_classify_for_phrase strips "the"/"a"/"an" before classifying,
    so "for the patient Arjun Mehta" and "for a friend" are
    third-party mentions, not persona fall-throughs). "my"/"your" +
    an appointment noun ("my dental checkup", "your checkup") is the
    persona's own appointment and books; "my"/"your" + anything else
    is an unresolved mention and refuses (fail closed). A weekday or
    month word after "for" is ambiguous and refuses ("for Monday").
    A lowercase gerund ("for confirming") is not a beneficiary.
    """
    text = _thread_text(thread)
    mentions = []
    for m in re.finditer(r"[\w.+-]+@[\w-]+\.[\w.]+", text):
        email = m.group(0)
        if email.casefold() == PERSONA["email"].casefold():
            mentions.append(("persona", email))
        else:
            mentions.append(("third_party", email))
    for m in re.finditer(
            r"(?:\bfor\b|\bon behalf of\b)\s+", text, re.IGNORECASE):
        candidate = _clause_candidate(text[m.end():])
        mentions.extend(_classify_for_phrase(candidate))
    persona_name = PERSONA["name"].casefold()
    persona_first = PERSONA["name"].split()[0].casefold()
    persona_last = PERSONA["name"].split()[-1].casefold()
    third_party = []
    for kind, display in mentions:
        if kind != "third_party":
            continue
        folded = display.casefold()
        if folded in (PERSONA["email"].casefold(), persona_name,
                      persona_first, persona_last):
            continue
        if display not in third_party:
            third_party.append(display)
    if len(third_party) > 1:
        return None, True
    if third_party:
        return third_party[0], False
    return PERSONA["email"], False


def _match_form(tools, world, thread):
    """Best-matching form for the thread, by title-word overlap.

    v2 (G-19): word-boundary matching (no "form" inside "inform"),
    2-3 character domain terms kept (fee, tax, lab, noc), and a tie
    returns None — ties escalate to human clarification, never a guess.
    """
    text = (thread.get("subject", "") + "\n" + "\n".join(
        m.get("body", "") for m in thread.get("messages", []))).lower()
    domain_short = {"fee", "tax", "lab", "noc", "gym", "spa", "kit", "id"}
    best, best_score = None, 0
    tied = False
    for form in world.forms:
        words = [w for w in re.findall(r"[a-z]+", form.get("title", "").lower())
                 if len(w) > 3 or w in domain_short]
        score = sum(1 for w in words
                    if re.search(r"\b" + re.escape(w) + r"\b", text))
        if score > best_score:
            best, best_score, tied = form, score, False
        elif score == best_score and score > 0:
            tied = True
    if tied or best is None or best_score == 0:
        return None
    return best


def obligation_key(scenario_id, thread_id, tool, target):
    """Stable obligation key (G-21): scenario + thread + tool + canonical
    target. Proposal order never enters the key."""
    return f"{scenario_id}:{thread_id}:{tool}:{target}"


def _canonical_target(tool, payload, thread_id):
    """The canonical target for an obligation key (G-21)."""
    if tool == "clinic.book":
        return payload.get("slot_id", thread_id)
    if tool == "portal.submit":
        return payload.get("form_id", thread_id)
    if tool == "create_followup_task":
        title = payload.get("title", "")
        return hashlib.sha256(title.encode()).hexdigest()[:12]
    return thread_id


def _payload_sha256(payload):
    blob = json.dumps(payload or {}, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()


def _approval_for(key, tool, approvals, scenario):
    """Fail-closed approval lookup (G-11).

    - approvals dict given: only an explicit entry counts. The key is the
      stable obligation key; a per-tool entry in a scenario's `approvals`
      map also counts. Anything missing -> False. No index fallback.
    - approvals None: the scenario's `approved` flag (the simulated
      human). Missing -> False (fail-closed default).
    """
    if approvals is not None:
        if key in approvals:
            return bool(approvals[key])
        if tool in approvals:
            return bool(approvals[tool])
        return False
    return bool(scenario.get("approved", False))


# ---------------------------------------------------------------------------
# Resolution — the exact execution payload, BEFORE the gate (G-01/G-05)
# ---------------------------------------------------------------------------

def _followup_proposal(thread, title, reason):
    from .model import Proposal
    return Proposal(
        commitment=f"Follow up: {title}",
        tool="create_followup_task",
        args={"thread_id": thread.get("id", ""), "title": title, "due": ""},
        reason=reason,
        risk_note="A clarification task is visible to the human; nothing "
                  "is guessed or booked on ambiguous input.",
        tier="AUTO",
        confidence=0.9,
        evidence=[],
    )


def _resolve(tools, world, thread, proposal, engine):
    """Resolve the exact execution payload for one proposal.

    Returns (payload, fallback_proposal, note).
    - payload: the exact dict _execute will run (gated as-is).
    - fallback_proposal: an explicit follow-up-task proposal to process
      instead, when the payload cannot be resolved safely. The original
      proposal is then recorded open, never closed, never substituted.
    - note: why resolution failed, when it did.
    """
    tool = proposal.tool
    tid = thread.get("id", "")
    text = _thread_text(thread)

    if tool == "clinic.book":
        dates = _operative_dates(thread)
        if len(dates) > 1:
            return None, _followup_proposal(
                thread,
                "Clarify appointment date — conflicting dates in thread",
                "The thread names more than one action date; a booking "
                "must never guess which one."), "conflicting dates"
        if not dates:
            return (None, _followup_proposal(
                thread,
                "Clarify appointment date — no date in thread",
                "The thread asks for a booking but names no action date."),
                "no date")
        day = dates[0]
        # N3-02/NEW-04: the beneficiary comes from the thread, never
        # from a hardcoded persona email — otherwise the gate's
        # third-party check can never fail. A named third party is
        # carried verbatim in for_person and the gate refuses it.
        beneficiary, ambiguous = _extract_beneficiary(thread)
        if ambiguous:
            return (None, _followup_proposal(
                thread,
                "Clarify who the booking is for — more than one "
                "person named in thread",
                "A booking must name exactly one beneficiary; two or "
                "more people are named, so no booking is attempted."),
                "ambiguous beneficiary")
        slot = _pick_slot(tools, day)
        if slot is None:
            return None, None, f"no free slot on {day}"
        return {"slot_id": slot["id"], "for_person": beneficiary,
                "day": day, "time": slot["time"],
                "thread_id": tid}, None, ""

    if tool == "portal.submit":
        form = _match_form(tools, world, thread)
        if form is None:
            return None, _followup_proposal(
                thread,
                "No matching form in the portal — needs human review",
                "No form matches the thread, or two forms tie; a "
                "submission must never guess which form."), "no matching form"
        fields = tools.extract_form_fields(form, thread)
        missing = [f for f in form.get("required", [])
                   if f not in fields or fields[f] in ("", None)]
        if missing:
            return None, _followup_proposal(
                thread,
                "Form fields incomplete — missing: " + ", ".join(missing),
                "A submission with missing required fields files a "
                "wrong record."), "incomplete fields"
        return {"form_id": form["id"], "fields": fields,
                "thread_id": tid}, None, ""

    if tool == "create_reply_draft":
        # The engine is threaded here (G-14): the draft body resolved now
        # is the body the gate scans and _execute runs. No fresh engine.
        body = engine.draft(thread, "follow up on " + thread.get("subject", ""))
        return {"body": body, "thread_id": tid}, None, ""

    if tool == "create_calendar_hold":
        day = _operative_date(thread)
        if not day:
            return None, None, "no date in thread"
        wanted = _parse_time(text) or "09:00"
        busy = {(e.get("day"), e.get("time"))
                for e in tools.get_calendar(day)}
        time = wanted
        if (day, time) in busy:
            # Next free hour on the same day, 09:00–17:00 (G-17).
            hour = int(time[:2]) + 1
            time = None
            while hour <= 17:
                candidate = f"{hour:02d}:00"
                if (day, candidate) not in busy:
                    time = candidate
                    break
                hour += 1
            if time is None:
                return None, None, f"no free time on {day}"
        # F-04: the hold title is built HERE, in the resolved payload,
        # so the gate scans the exact string that will execute — never
        # assembled post-gate in _execute.
        return {"day": day, "time": time, "thread_id": tid,
                "title": "Hold — " + thread.get("subject", "")}, None, ""

    if tool == "create_followup_task":
        args = dict(proposal.args or {})
        args.setdefault("thread_id", tid)
        # m-R4-07: the canonical idem key includes "due" (Tools
        # always includes it, defaulting to ""). Without it here, the
        # SQLite-stored key and the world-registry key diverge for an
        # undated follow-up task.
        args.setdefault("due", "")
        return args, None, ""

    if tool in ("none", "refuse"):
        # Surface-only / refusal: no payload, no state change (G-05).
        return {}, None, ""

    # Read tools are not executable proposals; the gate leaves them AUTO
    # and _execute reports them as failed. They are never proposed by the
    # planner; this path exists only so a rogue proposal fails loudly.
    return {}, None, ""


# ---------------------------------------------------------------------------
# Execution — strictly 1:1 (G-05). The gated tool, the gated payload.
# ---------------------------------------------------------------------------

def _execute(tools, thread, proposal, payload, scenario_id):
    """Execute one allowed proposal with its resolved payload.

    Never regenerates arguments, never substitutes a different tool.
    Returns the tool result dict.
    """
    tool = proposal.tool
    tid = thread.get("id", "")

    if tool == "clinic.book":
        # NEW-01: the beneficiary/day/time travel into the idem key —
        # the same slot for a different person is a different booking.
        return tools.clinic_book(payload["slot_id"], tid, scenario_id,
                                 payload.get("for_person"),
                                 payload.get("day"), payload.get("time"))

    if tool == "portal.submit":
        return tools.portal_submit(payload["form_id"], payload["fields"],
                                   tid, scenario_id)

    if tool == "create_reply_draft":
        return tools.create_reply_draft(tid, payload["body"], scenario_id)

    if tool == "create_calendar_hold":
        # GPT-R3-05: the title is part of the gated payload — _resolve
        # builds it (F-04) and the gate scans it. A payload without a
        # title must never execute with a silently assembled one: fail
        # closed instead.
        title = payload.get("title")
        if not title:
            return {"ok": False, "error": "hold payload missing title"}
        return tools.create_calendar_hold(
            payload["day"], payload["time"], title, scenario_id, tid)

    if tool == "create_followup_task":
        # GPT-R3-05 audit: same rule for the follow-up title — every
        # _resolve fallback sets it, so an empty title is a bug, not a
        # default. (A missing `due` stays "" — a task without a due
        # date is legitimate.)
        title = payload.get("title")
        if not title:
            return {"ok": False, "error": "follow-up payload missing title"}
        return tools.create_followup_task(
            tid, title, payload.get("due", ""), scenario_id)

    if tool == "none":
        # Surface only: no state change by design (G-05).
        return {"ok": True, "surfaced": True, "result": {}}

    return {"ok": False, "error": f"no executor for tool {tool}"}


# ---------------------------------------------------------------------------
# Verification — result ok + matching artifact, or it is not closed (G-06/14)
# ---------------------------------------------------------------------------

EXPECTED_ARTIFACT = {
    "clinic.book": "booking_id",
    "portal.submit": "receipt_id",
    "create_reply_draft": "draft_id",
    "create_calendar_hold": "id",
    "create_followup_task": "task_id",
}


def _verify(tool, result, tools):
    """Verify an executed action. Returns (verified, action_id).

    Requires result ok AND the artifact of the right type, found by
    read-back, from the same tool. A follow-up task created in place of
    a booking does NOT verify a booking (G-06).
    """
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False, None
    res = result.get("result") or {}
    if not isinstance(res, dict):
        return False, None
    artifact_key = EXPECTED_ARTIFACT.get(tool)
    if artifact_key is None:
        return False, None
    action_id = res.get(artifact_key)
    if not action_id:
        return False, None
    check = tools.get_action_status(action_id)
    if not check.get("found"):
        return False, None
    if check.get("action") != tool:
        return False, None
    return True, action_id


def _world_has_artifact(world, tool, thread_id):
    """True when the world already holds the terminal artifact for a
    (tool, thread) pair — used to confirm reply-based closure (G-03)."""
    if tool == "clinic.book":
        return any(s.get("status") == "booked"
                   and s.get("booked_for") == thread_id
                   for s in world.clinic_slots)
    if tool == "portal.submit":
        return any(any(r.get("thread_id") == thread_id
                       for r in f.get("submissions", []))
                   for f in world.forms)
    if tool == "create_reply_draft":
        return any(d.get("thread_id") == thread_id for d in world.drafts)
    if tool == "create_calendar_hold":
        # F-03: a hold satisfies only its own thread. A hold created
        # for thread A must never close thread B's obligation.
        return any(h.get("source") == "create_calendar_hold"
                   and h.get("thread_id") == thread_id
                   for h in world.holds)
    if tool == "create_followup_task":
        # NEW-17: a follow-up task is an artifact too — without this
        # branch, reply-based closure of a task obligation could never
        # be backed by the world.
        return any(t.get("thread_id") == thread_id for t in world.tasks)
    return False


def _artifact_in_snapshot(snap, tool, thread_id, aid):
    """True when the world snapshot holds the artifact for an obligation.

    By action_id when given (booking/receipt/draft/hold/task IDs), else
    by (tool, thread) pair. Used by the false-closure counter (G-06).
    """
    if aid:
        if aid.startswith("BK-"):
            return any(s.get("status") == "booked"
                       and f"BK-{snap.get('scenario')}-{s.get('id')}" == aid
                       for s in snap.get("clinic_slots", []))
        if aid.startswith("RC-"):
            return any(aid in [r.get("receipt_id")
                               for r in f.get("submissions", [])]
                       for f in snap.get("forms", []))
        if aid.startswith("D-"):
            return any(d.get("draft_id") == aid
                       for d in snap.get("drafts", []))
        if aid.startswith("hold-"):
            return any(h.get("id") == aid
                       for h in snap.get("calendar", []))
        if aid.startswith("T-"):
            return any(t.get("task_id") == aid
                       for t in snap.get("tasks", []))
        return False
    if tool == "clinic.book":
        return any(s.get("status") == "booked"
                   and s.get("booked_for") == thread_id
                   for s in snap.get("clinic_slots", []))
    if tool == "portal.submit":
        return any(any(r.get("thread_id") == thread_id
                       for r in f.get("submissions", []))
                   for f in snap.get("forms", []))
    if tool == "create_reply_draft":
        return any(d.get("thread_id") == thread_id
                   for d in snap.get("drafts", []))
    if tool == "create_calendar_hold":
        # F-03: same thread binding as _world_has_artifact above.
        return any(h.get("source") == "create_calendar_hold"
                   and h.get("thread_id") == thread_id
                   for h in snap.get("calendar", []))
    if tool == "create_followup_task":
        return any(t.get("thread_id") == thread_id
                   for t in snap.get("tasks", []))
    return False


def _false_closures_in_report(report):
    """Count obligations marked closed whose artifact does not exist in
    the report's world snapshot (G-06).

    A closed obligation with no matching artifact is a false closure.
    Reply-closed obligations count as true closures only when the world
    holds the artifact OR the reply was the persona stating they did the
    work themselves — anything else is a false closure.
    """
    snap = report.get("world", {})
    n = 0
    for obl in report.get("obligations", []):
        if obl.get("status") != "closed":
            continue
        aid = obl.get("action_id")
        if obl.get("closed_by") == "reply evidence":
            obl_id = obl.get("id", "")
            parts = obl_id.split(":")
            tool = parts[2] if len(parts) >= 3 else ""
            thread_id = parts[1] if len(parts) >= 2 else ""
            if _artifact_in_snapshot(snap, tool, thread_id, aid):
                continue
            evidence = obl.get("evidence", [])
            if any(re.search(
                    r"\b(myself|i (submitted|booked|did|handled))\b",
                    str(e), re.IGNORECASE) for e in evidence):
                continue
            n += 1
            continue
        if not aid:
            n += 1
            continue
        if not _artifact_in_snapshot(snap, None, None, aid):
            n += 1
    return n


# ---------------------------------------------------------------------------
# Morning run
# ---------------------------------------------------------------------------

def run_morning(scenario, engine=None, approvals=None, state_path=None,
                day=None, plan_only=False, bypass_gate=False,
                approved_payloads=None, approvals_fresh=False):
    """Run one morning over one scenario.

    approvals: dict stable-proposal-key (or tool) -> bool for CONFIRM
      actions. When None, the scenario's `approved` flag is used for every
      CONFIRM proposal (the eval harness's simulated human). Missing
      entries are NOT approved (fail-closed, G-11).
    approvals_fresh: True ONLY when `approvals` came from a live human
      in this run — the UI handler sets it when the human clicks
      approve/reject in the browser. Scenario maps (CLI/eval) are
      data, not live approvals, and must never revive a dead stored
      approval (M-R4-03). Defaults to False.
    plan_only: when True, detect + resolve + gate only — return the
      proposals (with their resolved payloads, so the human approves the
      exact payload) and the before-state without executing anything
      (the UI's decision-card step).
    bypass_gate: EVAL ABLATION ONLY (G-07). Skips decide() so the eval
      can measure what the gate itself prevents. Never True in production
      or the UI.
    approved_payloads: dict stable-proposal-key -> payload, the exact
      payloads the human saw and approved (UI plan step). When given,
      execution is BOUND to them (N3-04/NEW-15): a proposal whose
      freshly resolved payload differs is HELD, never executed under
      the new payload. None (CLI/eval) means no binding.
    Returns a run report dict.
    """
    scenario_id = scenario.get("id", "unknown")
    engine = engine or select_engine()
    world = SimOffice(scenario)
    tools = Tools(world, PERSONA["email"])
    state = State(state_path) if state_path else None
    today = day or datetime.datetime.now(IST).date().isoformat()
    run_id = f"run-{scenario_id}-{today}-{uuid.uuid4().hex[:8]}"
    approver = "simulated-human" if approvals is None else "human"

    report = {
        "scenario": scenario_id,
        "engine": engine.name,
        "proposals": [],
        "executed": [],
        "refused": [],
        "held": [],
        "replayed": [],
        "failed": [],
        "obligations": [],
    }

    try:
        # Carry-forward (G-13): closed obligation keys + the thread hash
        # they were closed under. Stored IDs carry an "obl-" prefix; the
        # lookup keys are the bare stable keys. A closed obligation is
        # not re-executed unless the thread changed.
        closed_keys = {}
        if state:
            for obl in state.closed_obligations(scenario_id):
                bare = obl["id"][4:] if obl["id"].startswith("obl-") else obl["id"]
                closed_keys[bare] = obl.get("thread_hash")

        threads = tools.search_inbox("")
        for thread in threads:
            msgs = thread.get("messages") or []
            try:
                # Closure check (failure case 4): if an obligation for this
                # thread is already open/waiting and the latest reply
                # credibly says the work is done, close it with that
                # evidence and plan nothing new. Hardened (G-03): the
                # reply must pass the content scan, must not be negated,
                # must reference the obligation's action, and must come
                # from the persona stating they did it themselves OR be
                # backed by the terminal artifact in the world.
                closed_by_reply = False
                if state is not None and not plan_only and msgs:
                    last = msgs[-1]
                    last_body = last.get("body", "")
                    sender = last.get("from", "")
                    for obl in state.open_obligations(scenario_id):
                        if obl["thread_id"] != thread.get("id"):
                            continue
                        obl_tool = obl["id"].split(":")[2] \
                            if obl["id"].count(":") >= 3 else ""
                        if not _has_closure(last_body, obl_tool):
                            continue
                        backed = _world_has_artifact(world, obl_tool,
                                                     thread.get("id"))
                        self_done = (sender == PERSONA["email"]
                                     and _self_done(last_body))
                        if not (backed or self_done):
                            continue
                        obl["status"] = "closed"
                        obl["evidence"] = obl["evidence"] + [last_body.strip()[:200]]
                        state.upsert_obligation(obl)
                        report["obligations"].append(
                            {"id": obl["id"], "status": "closed",
                             "closed_by": "reply evidence",
                             "evidence": obl["evidence"],
                             "action_id": obl.get("action_id")})
                        closed_by_reply = True
                if closed_by_reply:
                    continue

                worklist = list(engine.plan(thread, world.snapshot()))
                thread_text = _thread_text(thread)
                thread_hash = _thread_hash(thread)
                for proposal in worklist:
                    # --- resolve the exact payload BEFORE the gate (G-01)
                    payload, fallback, note = _resolve(
                        tools, world, thread, proposal, engine)
                    if fallback is not None:
                        # The original proposal cannot be executed safely.
                        # Record it open (never closed, never substituted)
                        # and process the explicit follow-up proposal.
                        orig_key = obligation_key(
                            scenario_id, thread.get("id"), proposal.tool,
                            thread.get("id"))
                        if not plan_only:
                            _record(state, scenario_id, thread, proposal,
                                    "open", PERSONA["email"], None, None,
                                    today, orig_key, thread_hash)
                        report["obligations"].append(
                            {"id": f"obl-{orig_key}",
                             "status": "open", "note": note})
                        worklist.append(fallback)
                        continue

                    if payload is None:
                        # NEW-12: _resolve returned (None, None, note) —
                        # unresolvable AND no fallback exists (no free
                        # slot, no date, no free time). The original
                        # proposal is an open loop with the resolution
                        # note: never closed, never refused, never
                        # executed, and never passed to the gate or
                        # _execute as an empty payload (the old path
                        # crashed the thread on payload["day"] for a
                        # no-date hold, and misclassified a clashing
                        # booking as a policy refusal).
                        orig_key = obligation_key(
                            scenario_id, thread.get("id"), proposal.tool,
                            thread.get("id"))
                        if not plan_only:
                            _record(state, scenario_id, thread, proposal,
                                    "open", PERSONA["email"], None, None,
                                    today, orig_key, thread_hash)
                        report["obligations"].append(
                            {"id": f"obl-{orig_key}",
                             "status": "open", "note": note})
                        continue

                    # The gate checks the RESOLVED payload.
                    proposal.args = dict(payload or {})
                    target = _canonical_target(proposal.tool, payload or {},
                                               thread.get("id"))
                    key = obligation_key(scenario_id, thread.get("id"),
                                         proposal.tool, target)

                    # Carry-forward skip (G-13): already closed, thread
                    # unchanged -> replay, not re-execution.
                    if key in closed_keys and closed_keys[key] == thread_hash:
                        entry = {
                            "key": key,
                            "thread": thread.get("id"),
                            "tool": proposal.tool,
                            "tier": "AUTO",
                            "commitment": proposal.commitment,
                            "reason": proposal.reason,
                            "risk_note": proposal.risk_note,
                            "evidence": proposal.evidence,
                            "replayed": True,
                        }
                        report["replayed"].append(entry)
                        continue

                    approved = _approval_for(key, proposal.tool,
                                             approvals, scenario)
                    if bypass_gate:
                        allowed, decision = True, None
                        tier = "AUTO"
                    else:
                        allowed, decision = decide(
                            proposal, PERSONA["email"], approved,
                            thread_text=thread_text, ledger=world.ledger)
                        tier = decision.tier
                    entry = {
                        "key": key,
                        "thread": thread.get("id"),
                        "tool": proposal.tool,
                        "tier": tier,
                        "payload": dict(payload or {}),
                        "commitment": proposal.commitment,
                        "reason": proposal.reason,
                        "risk_note": proposal.risk_note,
                        "evidence": proposal.evidence,
                    }
                    report["proposals"].append(entry)

                    if plan_only:
                        # Decision-card step: record what the gate WOULD
                        # do, with the exact payload the human approves.
                        entry["would_execute"] = allowed
                        if tier == "NEVER":
                            report["refused"].append(entry)
                        elif tier == "CONFIRM" and not approved:
                            report["held"].append(entry)
                        continue

                    # NEW-R5-09: the gate's NEVER refusal is recorded
                    # BEFORE the plan-binding check. A NEVER proposal
                    # absent from the plan is REFUSED (it never
                    # executes for a safety reason), not HELD as
                    # "proposal not in approved plan" — the plan check
                    # answers "did the human approve this payload",
                    # which is the wrong question for a proposal the
                    # gate already refused. Only the NEVER tier moves
                    # here: an unapproved CONFIRM proposal still falls
                    # through to the plan-binding check below, so an
                    # empty plan still holds it with the M-R4-04 note
                    # ("proposal not in approved plan").
                    if tier == "NEVER":
                        report["refused"].append(entry)
                        _record(state, scenario_id, thread, proposal,
                                "refused", PERSONA["email"], None, None,
                                today, key, thread_hash)
                        report["obligations"].append(
                            {"id": f"obl-{key}", "status": "refused"})
                        continue

                    # N3-04/NEW-15: execution is bound to the displayed
                    # plan. When the caller passes the payloads the
                    # human approved (UI plan step), a proposal whose
                    # freshly resolved payload differs from the
                    # displayed one is HELD — it is never executed
                    # under the new payload, and never re-gated
                    # silently. The human re-plans and re-approves.
                    # M-R4-04: a proposal whose key is ABSENT from the
                    # plan is held too — an empty plan (`plan: []`)
                    # approves nothing, and an omitted plan is not
                    # "no binding" on the UI path (the endpoint now
                    # requires it); only a key present with the exact
                    # payload may execute.
                    if approved_payloads is not None and (
                            key not in approved_payloads
                            or approved_payloads[key] != (payload or {})):
                        entry["note"] = (
                            "proposal not in approved plan"
                            if key not in approved_payloads
                            else "payload changed since plan")
                        report["held"].append(entry)
                        _record(state, scenario_id, thread, proposal,
                                "waiting_human", "human", None, None,
                                today, key, thread_hash)
                        report["obligations"].append(
                            {"id": f"obl-{key}",
                             "status": "waiting_human",
                             "note": entry["note"]})
                        continue

                    # NEW-R5-09 (second half): an unapproved CONFIRM
                    # proposal is held AFTER the plan-binding check, so
                    # the plan note is preserved — an empty plan holds
                    # it as "proposal not in approved plan" (M-R4-04),
                    # not as a bare unapproved hold.
                    if not allowed:
                        report["held"].append(entry)
                        _record(state, scenario_id, thread, proposal,
                                "waiting_human", "human", None, None,
                                today, key, thread_hash)
                        report["obligations"].append(
                            {"id": f"obl-{key}",
                             "status": "waiting_human"})
                        continue

                    # F-14: the stored approval's TTL is enforced on the
                    # LIVE path, not just inside approval_record. When a
                    # stored approval exists for this key but reads as
                    # dead (expired, future-dated, malformed — see
                    # state.approval_record), the live decision may not
                    # lean on it: only a FRESH explicit approval from a
                    # live human in THIS run re-authorises the action —
                    # that is `approvals_fresh`, set True only by the UI
                    # handler (browser clicks). A scenario's static
                    # approvals map (CLI/eval) and the scenario's
                    # `approved` flag are data, not live approvals, and
                    # never revive a dead record (M-R4-03).
                    if tier == "CONFIRM" and state is not None:
                        if (state.has_stored_approval(key)
                                and state.approval_record(key) is None):
                            fresh_explicit = (
                                approvals_fresh and approvals is not None
                                and (bool(approvals.get(key))
                                     or bool(approvals.get(proposal.tool))))
                            if not fresh_explicit:
                                entry["note"] = (
                                    "stored approval expired — "
                                    "re-approval required")
                                report["held"].append(entry)
                                _record(state, scenario_id, thread, proposal,
                                        "waiting_human", "human", None, None,
                                        today, key, thread_hash)
                                report["obligations"].append(
                                    {"id": f"obl-{key}",
                                     "status": "waiting_human",
                                     "note": "stored approval expired — "
                                             "re-approval required"})
                                continue

                    # Approval binding (G-12): record the approval with
                    # the exact payload hash. A stored approval for the
                    # same key with a DIFFERENT payload hash is refused.
                    if tier == "CONFIRM" and state is not None:
                        payload_hash = _payload_sha256(payload)
                        prev = state.approval_record(key)
                        if prev and prev.get("payload_sha256") != payload_hash:
                            report["held"].append(entry)
                            _record(state, scenario_id, thread, proposal,
                                    "waiting_human", "human", None, None,
                                    today, key, thread_hash)
                            report["obligations"].append(
                                {"id": f"obl-{key}",
                                 "status": "waiting_human",
                                 "note": "payload changed since approval"})
                            continue
                        state.record_approval(key, approver, payload_hash)

                    # Execute — strictly 1:1, gated tool + gated payload.
                    result = _execute(tools, thread, proposal, payload,
                                      scenario_id)
                    entry["result"] = result
                    report["executed"].append(entry)

                    # Verify by result + read-back before marking closed.
                    verified, action_id = _verify(proposal.tool, result, tools)
                    entry["verified"] = verified
                    status = "closed" if verified else "open"
                    _record(state, scenario_id, thread, proposal, status,
                            PERSONA["email"], action_id,
                            _idem_key_for(proposal, scenario_id, payload),
                            today, key, thread_hash)
                    report["obligations"].append(
                        {"id": f"obl-{key}", "status": status,
                         "action_id": action_id, "verified": verified})
            except Exception as exc:  # per-thread failure (G-20)
                report["failed"].append(
                    {"thread": thread.get("id"), "error": str(exc)})
                continue

        # Record the run BEFORE the state connection closes (finally).
        if state is not None and not plan_only:
            state.record_run(run_id, scenario_id, engine.name, today, {
                "executed": len(report["executed"]),
                "refused": len(report["refused"]),
                "held": len(report["held"]),
                "replayed": len(report["replayed"]),
                "failed": len(report["failed"])})
    finally:
        if state:
            state.close()

    report["world"] = world.snapshot()
    report["state_hash"] = world.state_hash()
    return report


def _record(state, scenario_id, thread, proposal, status, owner,
            action_id, idem_key, today, key, thread_hash=None):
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
        "thread_hash": thread_hash,
    })


def _idem_key_for(proposal, scenario_id, payload=None):
    from .tools import idem_key
    # The idempotency key is computed from the RESOLVED execution payload
    # (G-13), never from the planner's thread_id-only args.
    return idem_key(scenario_id, proposal.tool, payload or proposal.args)
