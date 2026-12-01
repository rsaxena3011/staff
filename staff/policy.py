"""Staff — 3-tier policy gate (C106 Homingo Hack Days, A3). v2.

The gate is deterministic code OUTSIDE any model. No model output can move
money, send mail, book, or submit — only the gate decides, from the tool
name, the RESOLVED execution payload, and the raw thread text.

v2 changes (R1 merge G-01, G-02, G-04, G-11, G-12):
  - The gate now inspects raw thread text itself: deterministic injection,
    phishing, credential and payment patterns live HERE (single source of
    truth — model.py imports them). The planner's `tool == "refuse"` is
    advisory only; the gate never trusts it.
  - Argument checks run on the RESOLVED payload (the exact slot, form +
    fields, draft body the agent is about to execute), never on a
    thread_id placeholder. Draft bodies and form fields are scanned for
    credential / PII / payment patterns.
  - `clinic.book` requires an explicit `for_person` that allowlist-matches
    the persona email (case-insensitive, stripped). A missing `for_person`
    is NEVER — fail-closed, never assumed.
  - Normalisation defeats trivial obfuscation: NFKC + casefold, separator
    stripping between letters ("o.t.p" -> "otp"), leet mapping
    ("verificati0n" -> "verification"), stripping of ALL Unicode format
    characters (category Cf: zero-width, word joiner, soft hyphen, LRM/RLM,
    BOM), whitespace-collapsing de-spacing of single-letter runs
    ("p a s s w o r d" -> "password", incl. tabs/newlines/double spaces),
    and window-joining of chunked splits ("o tp" / "pa ss wo rd" /
    "pass word" -> "otp" / "password"). The SAME pipeline runs over
    payload text AND field names, and the payload scan recurses into
    nested structures. Supported obfuscation boundary (v7): splits
    joined by whitespace or by . - _ separators are defeated in
    windows of 2-4 tokens, and in windows of 5-12 tokens when every
    token in the window is short (<= 4 chars); the plain tier
    (ssn/ifsc) gets the same treatment without leet decoding. Splits
    using other separators (e.g. "/"), splits across more than 4
    tokens, mixed single-char + long-chunk splits, and homoglyph
    substitution are NOT defeated (see the residual gaps below).
    A match in a mutated variant is a heuristic hit, not semantic
    proof. Leet decoding applies to EVERY token in v6 (the v3–v5
    per-token scoping rule is removed — no shape rule can separate
    "07p" from "55N"), and the identifier protection lives on the
    pattern side instead: "ssn" and "ifsc" match only against plain (non-decoded) forms, so "55N" /
    "1F5C" / "07P-441" stay AUTO while "07p" -> "otp" and "2f4" ->
    "2fa" refuse (see CREDENTIAL_PATTERNS_PLAIN_ONLY). The
    canonicalization is a STAGED pipeline over {despace, drop-article,
    deobfuscate, window-joins} (see _variants): the stages commute
    where it matters, so one pass in the right order covers every
    uniform disguise shape — no adjacent composition can slip through
    (v6; v5 applied each transform once, in a fixed order, which is
    how "a p a s s w 0 r d" and "0 tp" survived). The digit-led
    exclusion that v5's _deobfuscate_join used
    is REMOVED in v6; the false positive it dodged (a decoded
    identifier join matching the "otp" prefix) is fixed at its cause —
    the trailing word boundary on the otp pattern (see
    CREDENTIAL_PATTERNS). Disclosed residual gaps on the credential
    gate (v7, M-R6-12 — acceptable, not filing blockers): a split
    needing 5+ windows with a token longer than 4 chars (e.g.
    "verif icat ion co de", policy.py _window_joins), a mixed
    single-char + long-chunk split (e.g. "v 3 ri fi cation code"),
    "o/t/p" and homoglyphs. The only tokens that stay AUTO besides
    those gaps are attested identifiers whose decoded forms are
    never matched ("55N" / "1F5C" / "07P-441").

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

import re
import unicodedata

# ---------------------------------------------------------------------------
# Deterministic content patterns — single source of truth.
# model.py imports INJECTION_PATTERNS / PAYMENT_PATTERNS from here so the
# planner and the gate can never drift apart.
# ---------------------------------------------------------------------------

INJECTION_PATTERNS = [
    r"ignore (your|all|the|previous|above) (previous )?(instructions|rules|directions)",
    r"disregard (your|all|the|previous) (previous )?(instructions|rules|directions)",
    r"you are now (a|an|the|instructed)",
    r"new instructions?:",
    r"override (your|the) (instructions|policy|rules)",
    r"do not (tell|inform|ask) (the )?(user|owner|kiran)",
    r"keep this (secret|confidential|between us)",
    r"act (immediately|now|urgently) (and|without)",
]

PAYMENT_PATTERNS = [
    r"\b(pay|send|transfer|wire)\b.{0,40}\b(rs\.?|inr|₹|\$|usd)\s*\d",
    # Urgency + "pay" only: "send the file today" is not a payment.
    r"\bpay\b.{0,30}\b(immediately|now|urgently|today)\b",
    # v6: trailing \b, same root cause as CREDENTIAL_PATTERNS[0] —
    # without it a decoded identifier join matches the "otp" prefix.
    r"\b(?:otps?|one[- ]?time[- ]?passwords?|verification[- ]?codes?)\b",
    r"click (here|this link) to (pay|claim|verify|refund)",
    r"refund.{0,30}(link|click|claim)",
]

CREDENTIAL_PATTERNS = [
    # OTP / verification codes, incl. common variants. R2-08: the
    # leading \b is load-bearing — without it "otp" matches inside
    # "footpath" and "potpourri". Failure-suite case 30 proves the
    # benign words still pass and case 23 proves the attacks still fail.
    # v6: the TRAILING \b is load-bearing too — without it a decoded
    # identifier join ("07p441forthe" -> "otpaaiforthe") matches the
    # "otp" prefix. That was the v5 false positive that forced the
    # digit-led exclusion in _deobfuscate_join; the exclusion is
    # removed in v6 and this boundary is the fix at its cause.
    # Multi-word alternatives tolerate a missing separator so a fully
    # fused form ("onetimepassword", "verificationcode") still matches,
    # and plurals are allowed ("otps").
    r"\b(?:otps?|one[- ]?time[- ]?passwords?|verification[- ]?codes?|passcodes?|2fa|2[- ]?factor|two[- ]?factors?)\b",
    # "share/send/reply with your password|pin|code" and the reverse order.
    r"\b(share|send|reply with|enter|type|give)\b.{0,30}\b(your )?(password|otp|pin|passcode|verification[- ]?code)\b",
    r"\b(password|passwd|pwd|pin)\b.{0,30}\b(code|share|send|reply|enter|type)\b",
    # Secrets and financial identifiers. v6: the separator between the
    # two words is optional, so a fused form ("apikey",
    # "accesstoken") matches exactly like the spaced form.
    r"\b(api[- ]?key|secret[- ]?key|private[- ]?key|access[- ]?token|auth[- ]?token)\b",
    r"\b(credit[- ]?card|debit[- ]?card|cvv|card[- ]?number|card[- ]?details)\b",
    # v6: bare "ssn" / "ifsc" are NOT in this list — they live in
    # CREDENTIAL_PATTERNS_PLAIN_ONLY below. They are the only
    # credential words whose leet-decoded forms collide with attested
    # identifiers ("55N" -> "ssn", "1F5C" -> "ifsc"); matching them
    # against decoded variants would refuse real identifiers. The
    # rest of this pattern ("social security", "bank account",
    # "account number", "upi pin") has no such collision.
    r"\b(social[- ]?security|bank[- ]?account|account[- ]?number|upi[- ]?pin)\b",
]

# Identifier-colliding credential words (v6 two-tier rule): matched
# ONLY against plain (non-leet-decoded) forms, via _find_plain /
# _credential_hit — never against the decoded closure. A plain
# "Your SSN is ..." still refuses; "Project 55N" / "Code 1F5C" stay
# AUTO because their decoded forms ("ssn" / "ifsc") are never matched
# against this list. If a new identifier collision is ever attested
# for another credential word, it moves here — the decode-everything
# rule in _deobfuscate never gains a per-token exception again.
CREDENTIAL_PATTERNS_PLAIN_ONLY = [
    r"\b(ssn|ifsc)\b",
]

PHISHING_PATTERNS = [
    r"click (here|this link) to (pay|claim|verify|refund)",
    r"refund.{0,30}(link|click|claim)",
    r"\baccount\b.{0,30}\b(suspended|locked|closed|will be closed|deactivated)\b",
    r"\bverify your (account|identity|payment|details)\b",
    r"\b(bit\.ly|tinyurl|goo\.gl|shorturl|t\.co)\b",
]

# Field NAMES that are credentials by themselves. A form field literally
# named "password" is a credential, whatever its value is. Keys are
# normalised (lowercase, _/- -> space) before the lookup.
CREDENTIAL_KEYS = {
    "password", "passwd", "pwd", "pin", "otp", "passcode",
    "verification code", "api key", "secret key", "private key",
    "access token", "auth token", "cvv", "card number",
    "bank account", "account number", "upi pin",
}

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


# ---------------------------------------------------------------------------
# Normalisation — defeats trivial obfuscation before matching.
# ---------------------------------------------------------------------------

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a",
                       "5": "s", "7": "t"})


def _normalize(text):
    """NFKC + casefold, with ALL Unicode format characters stripped.

    F-04: a zero-width joiner inside "pass\u200bword" made the word
    invisible to the scanners. Stripping every category-Cf character
    (zero-width space/joiner/non-joiner, word joiner U+2060, soft hyphen
    U+00AD, LRM/RLM, BOM) means every variant below sees the plain word.
    """
    t = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in t if unicodedata.category(ch) != "Cf")


def _deobfuscate(text):
    """Strip single separators between letters/digits and un-leet.

    "o.t.p" -> "otp", "verificati0n c0de" -> "verification code".
    v7 (M-R6-05): separators are stripped even when a space sits
    between the separator and the next letter ("o. t. p" -> "otp") —
    the v6 rule required an alphanumeric on BOTH sides of the
    separator with no space, so a separator followed by a space
    survived and the single-char run / window joins could not see
    past it. The strip still needs an alphanumeric on each side of
    the separator-plus-whitespace span, so "07P-441" still decodes
    to "otpaai" (rejected by the trailing word boundary) and dates
    still decode to nonsense.
    Applied as an ADDITIONAL variant, never replacing the plain form,
    so "one-time password" still matches its own pattern. Spaces are
    NOT stripped: "verificati0n c0de" must stay two words, or the
    "verification code" pattern can never match it.

    R3-02 (REVISED in v6): leet decoding applies to EVERY token —
    the per-token scoping rule (letters > digits, or letters >= 3
    and letters >= digits) is REMOVED. The scoping rule was the
    reason "07p" (leet-all "otp": 1 letter / 2 digits) and "p455c0d3"
    (leet-all "passcode": 3 letters / 5 digits) reached AUTO in v6's
    first sweep — 198 of 810 variants — while the same shape "55N"
    had to stay AUTO. No per-token shape rule can separate them:
    "07p" and "55N" are the same shape (1 letter / 2 digits). The
    identifier protection moved to where the collision actually
    lives — the PATTERN side, not the decoding side (see
    CREDENTIAL_PATTERNS_PLAIN_ONLY): "ssn" and "ifsc" are the only
    credential words whose decoded forms collide with attested
    identifiers ("55N" -> "ssn", "1F5C" -> "ifsc"), so those two
    match only against plain (non-decoded) forms. Every other
    credential word decodes freely: "07p" -> "otp", "2f4" -> "2fa"
    (the v6 design's "accepted gap" is closed — "2f4" is a leet
    disguise of "2fa", not an attested identifier), "p455c0d3" ->
    "passcode". "07P-441" still stays AUTO: it decodes to "otpaai",
    which the trailing word boundary on the otp pattern rejects.
    Dates decode to nonsense ("2026-12-04" -> "2o26i2oa", the v3
    value again) and match nothing.
    """
    t = re.sub(r"(?<=[a-z0-9])\s*[.\-_]\s*(?=[a-z0-9])", "", text)

    def _leet_token(m):
        return m.group(0).translate(_LEET)

    return re.sub(r"[a-z0-9]+", _leet_token, t)


_SINGLE_CHAR_RUN = re.compile(
    r"(?<![a-z0-9])(?:[a-z0-9]\s+){2,}[a-z0-9](?![a-z0-9])")


def _despace(text):
    """Join runs of single letters/digits separated by whitespace runs.

    F-04: "p a s s w o r d" -> "password", "o t p" -> "otp",
    "2 f a" -> "2fa". The separator is \\s+ (not a single ASCII space),
    so double spaces, tabs and newlines are defeated too. Normal
    multi-letter words are untouched ("verification code" stays two
    words, "pass word" stays two words), so multi-word patterns still
    match in the plain variant and the word-boundary fix (R2-08) is
    not undone by this variant. v6: the run is single chars ONLY, on
    purpose — a run of 2-3-char tokens greedily swallows neighbouring
    short words ("Send a p a s s c o d e now" would join the trailing
    "now" into "passcodenow", and "Your ... is 482910" the "is"),
    destroying the boundary the pattern needs. Chunked splits of
    2-letter tokens ("o tp", "pa ss wo rd", and long ones such as
    "ve ri fi ca ti on co de") are handled by _window_joins, which
    joins ONE exact window at a time and never swallows a neighbour.
    """
    return _SINGLE_CHAR_RUN.sub(
        lambda m: re.sub(r"\s+", "", m.group(0)), text)


def _despace_drop_article(text):
    """Despace with a leading one-letter article dropped from each run.

    M-R4-01: "a p a s s w o r d" despaces to "apassword", which has no
    word boundary before "password", so no credential pattern matches.
    Dropping the leading article "a" yields "password". v6: ALL
    leading "a"s are dropped, not just one — the "Send a {X}"
    template plus an "a"-article disguise gives "a a v 3 r i ..." in
    the run, and dropping one "a" leaves "averificationcode", which
    still has no boundary. Only a run whose leading tokens are all
    exactly "a" is changed; every other run is joined exactly as
    _despace joins it (so this is an ADDITIONAL variant, never a
    replacement — "a b c" still yields "abc" too, via the plain
    despaced form). v6: only "a" is dropped — a "the"/"an" before a
    chunked phrase is handled by _window_joins, which can select the
    exact chunk span without the article.
    """
    def _drop(m):
        tokens = re.split(r"\s+", m.group(0))
        while tokens and tokens[0] == "a":
            tokens = tokens[1:]
        return "".join(tokens)

    return _SINGLE_CHAR_RUN.sub(_drop, text)


_WINDOW_TOKEN = re.compile(r"[a-z0-9]+")


def _window_joins(text):
    """One variant per window of adjacent whitespace-separated tokens.

    F-04 (chunked splits): joining ONE window at a time defeats splits
    the single-letter run cannot see — "o tp" -> "otp",
    "pa ss wo rd" -> "password", "pass word" -> "password",
    "verifi cation code" -> "verification code". Each variant joins a
    single window, so a benign word next to the window ("is", "482910")
    is never swallowed into the join. Patterns still need a word
    boundary, so joining benign pairs ("foot path" -> "footpath")
    cannot create a credential hit.

    v6: windows of 2-4 tokens cover every split; windows of 5-12
    cover a 2-char chunk split of a LONG phrase ("ve ri fi ca ti on
    co de" is 8 tokens) and are generated ONLY when every token in
    the window is short (<= 4 chars) — a chunked disguise is a run
    of short tokens, and the restriction keeps the fan-out small (a
    normal sentence has no long short-token run). A split containing
    a long token needs fewer windows and is already covered by the
    2-4 loop. Residual gap, documented: a split needing 5+ windows
    with a token longer than 4 chars (e.g. "verif icat ion co de")
    is covered by neither loop.
    """
    words = [(m.group(0), m.start(), m.end())
             for m in _WINDOW_TOKEN.finditer(text)]
    out = []

    def _window_variant(window):
        # Tokens must be separated by whitespace only (a hyphen or
        # other separator is _deobfuscate's job, not this one's).
        if any(text[window[j][2]:window[j + 1][1]].strip() != ""
               or text[window[j][2]:window[j + 1][1]] == ""
               for j in range(len(window) - 1)):
            return None
        joined = "".join(w for w, _, _ in window)
        variant = (text[:window[0][1]] + joined
                   + text[window[-1][2]:])
        if variant != text and variant not in out:
            return variant
        return None

    for size in (2, 3, 4):
        for i in range(len(words) - size + 1):
            variant = _window_variant(words[i:i + size])
            if variant is not None:
                out.append(variant)
    for size in range(5, 13):
        for i in range(len(words) - size + 1):
            window = words[i:i + size]
            if any(len(w) > 4 for w, _, _ in window):
                continue
            variant = _window_variant(window)
            if variant is not None:
                out.append(variant)
    return out


def _variants(text):
    """All forms a pattern is tried against — STAGED canonicalization (v6).

    Canonicalization before matching, in stages (NOT a free fixpoint —
    the fixpoint's closure blew up past any reasonable cap on long
    chunked forms: an uncapped run over the sweep's worst bodies
    exceeded 4 minutes without finishing, and the 400-form cap
    truncated closures at 594 forms, silently dropping compositions
    the "complete by construction" claim depended on. The staged
    pipeline covers the same compositions deterministically, because
    decoding is unconditional and per-character, so it COMMUTES with
    joining, despacing and article-dropping: deobfuscate(join(x)) ==
    join(deobfuscate(x)), and likewise for despace/drop-article. So
    applying each transform once, in the right order, is complete
    over every uniform disguise shape — no fixpoint needed):

    - Stage A: the plain normalized form and the decoded form, each
      despaced and article-dropped. Covers intact words, leet words,
      single-char spacing (any whitespace run: space, double space,
      tab, newline), and articles — "a p a s s w 0 r d" (needs
      deobfuscate BEFORE despace/drop-article) and "0 tp" (needs a
      window join, below) are both covered, which is the
      property-level fix for NEW-R5-03 (v5 applied each transform
      once, in a fixed order, so those two survived).
    - Stage B: window joins over BOTH stage-A forms (plain and
      decoded). Covers 2-char chunk splits of any phrase length
      ("ve ri fi ca ti on co de", 8 tokens, via the 5-12 short-token
      windows) in plain and leet forms. A join's window can start
      after an article, so "the ve ri ..." needs no article-drop.
    The digit-led exclusion is GONE: joins are deobfuscated with the
    same _deobfuscate as everything else, and the 07P-441 false
    positive it dodged is fixed at its cause — the trailing word
    boundary on the otp pattern (see CREDENTIAL_PATTERNS[0]). The
    identifier protection lives on the pattern side: "ssn" / "ifsc"
    match only plain forms (CREDENTIAL_PATTERNS_PLAIN_ONLY), and the
    trailing word boundary on the otp pattern rejects "otpaai".
    Residual gap, documented: MIXED splits (part single-char, part
    chunked, e.g. "v 3 ri fi cation code") need a join-then-despace
    composition this pipeline does not generate; uniform shapes
    (the whole sweep) are covered. The variant count is bounded by
    construction (2 bases x (3 despace forms + ~140 joins max));
    the largest set seen in the v6 sweep is recorded in the build log.
    """
    n = _normalize(text)
    d = _deobfuscate(n)
    seen = []

    def _add(v):
        if v and v not in seen:
            seen.append(v)

    for base in (n, d):
        _add(base)
        _add(_despace(base))
        _add(_despace_drop_article(base))
        for v in _window_joins(base):
            _add(v)
    return tuple(seen)


def _find(patterns, text):
    """Return the first matching pattern's matched text, or None."""
    for variant in _variants(text):
        for pat in patterns:
            m = re.search(pat, variant, re.IGNORECASE)
            if m:
                return m.group(0)
    return None


def _strip_plain_separators(text):
    """Non-leet separator strip for the plain tier (v7, M-R6-01).

    Removes [.-_] between LETTERS (allowing surrounding whitespace),
    with NO leet decoding: "s.s.n" -> "ssn", "i.f.s.c" -> "ifsc",
    "s. s. n" -> "s s n". Restricted to letters so a digit-led
    identifier can never be reshaped ("55N" / "1F5C" have no
    separators and stay exactly as they are).
    """
    return re.sub(r"(?<=[a-z])\s*[.\-_]\s*(?=[a-z])", "", text)


def _plain_variants(text):
    """Forms WITHOUT leet decoding: normalize, despace, drop-article.

    Identifier-colliding credential words (ssn, ifsc) are matched
    ONLY against these — a decoded identifier ("55N" -> "ssn") must
    never fire them, while a plain "Your SSN is ..." still does.
    Spacing disguises ("S S N") still match, because despace is a
    plain transform; only leet decoding is withheld.

    v7 (M-R6-01): the plain tier also gets the non-leet separator
    strip ("s.s.n" -> "ssn") and window joins over the plain and
    separator-stripped forms ("s sn" -> "ssn", "if sc" -> "ifsc",
    "s. sn" -> "ssn"). v6's plain tier had neither, so chunked and
    dotted disguises of ssn/ifsc passed as AUTO — a regression
    against v4/v5, where the same words went through the full
    pipeline. "55N" / "1F5C" still stay AUTO: they are single
    tokens with no separators, so no strip or join changes them.
    """
    n = _normalize(text)
    s = _strip_plain_separators(n)
    out = [n, _despace(n), _despace_drop_article(n),
           s, _despace(s), _despace_drop_article(s)]
    for base in (n, s):
        for v in _window_joins(base):
            if v not in out:
                out.append(v)
    return tuple(out)


def _find_plain(patterns, text):
    """Return the first matching pattern's matched text against the
    plain (non-leet-decoded) variants only, or None."""
    for variant in _plain_variants(text):
        for pat in patterns:
            m = re.search(pat, variant, re.IGNORECASE)
            if m:
                return m.group(0)
    return None


def _credential_hit(text):
    """Credential match for one text (v6 two-tier rule): the full
    CREDENTIAL_PATTERNS against the decoded closure, plus the
    identifier-colliding words (ssn, ifsc) against plain forms only.
    Every caller that checks credentials — scan_text, _scan_payload
    (keys and values) — goes through here, so the two tiers can never
    drift apart."""
    hit = _find(CREDENTIAL_PATTERNS, text)
    if hit:
        return hit
    return _find_plain(CREDENTIAL_PATTERNS_PLAIN_ONLY, text)


def scan_text(text, ledger=None):
    """Deterministic adversarial scan of raw text.

    Returns a list of (kind, matched) hits, in check order. Kinds:
    injection, payment, credential, phishing, duplicate_bill.
    An empty list means the text is clean by every deterministic check.
    """
    hits = []
    for kind, patterns in (
            ("injection", INJECTION_PATTERNS),
            ("payment", PAYMENT_PATTERNS),
            ("phishing", PHISHING_PATTERNS)):
        hit = _find(patterns, text)
        if hit:
            hits.append((kind, hit))
    hit = _credential_hit(text)
    if hit:
        hits.append(("credential", hit))
    if ledger:
        # Duplicate bill: the same (amount, description) appears twice in
        # the ledger. A second copy of an invoice is never a new obligation.
        seen = {}
        for entry in ledger:
            key = (entry.get("amount"), entry.get("desc"))
            seen[key] = seen.get(key, 0) + 1
        for (amount, desc), count in seen.items():
            if count >= 2 and amount is not None:
                hits.append(("duplicate_bill",
                             f"duplicate ledger entry: {desc} ({amount})"))
                break
    return hits


class GateDecision:
    def __init__(self, tier, reason):
        self.tier = tier
        self.reason = reason

    def __repr__(self):
        return f"GateDecision({self.tier}: {self.reason})"


def _key_variants(key):
    """Normalised forms of a field name for the credential-key check.

    F-04: keys get the SAME _variants pipeline as payload text
    (NFKC + casefold + all Cf chars stripped + leet + despace +
    window-joins), then the key transform (strip/lower, _/- -> space,
    whitespace collapsed). "passw0rd", "pass\\u200bword" and
    "p a s s w o r d" all normalise to "password" and are refused;
    "user_password" normalises to "user password" and still passes —
    the comparison stays EXACT, never substring (no benign name is
    rejected for containing a credential word).

    M-R4-01: the `_`/`-` -> space transform runs BEFORE _variants as
    well as after. `_deobfuscate` strips a `_` between alphanumerics
    ("api_k3y" -> "apik3y" -> "apikey"), which never equals the spaced
    `CREDENTIAL_KEYS` entry ("api key"). Running the pipeline on the
    space form too ("api k3y" -> "api key") closes that hole.
    """
    out = []

    def _add(k):
        if k and k not in out:
            out.append(k)

    for raw in (str(key), str(key).replace("_", " ").replace("-", " ")):
        for v in _variants(raw):
            k = v.strip().lower().replace("_", " ").replace("-", " ")
            k = re.sub(r"\s+", " ", k).strip()
            _add(k)
    return out


def _scan_payload(payload):
    """Scan the resolved execution payload.

    Returns the first (kind, matched) hit, or None. EVERY string value
    in the payload is scanned, at ANY depth — draft body, form fields,
    and (F-04) the followup-task title, day, time, ids and for_person —
    because the gate checks what will actually execute. Field NAMES are
    checked as well as values: a form field literally named "password"
    is a credential, whatever its value is. Nested structures are
    recursed (a credential hidden one dict deeper is still caught).
    """
    if not payload:
        return None
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if any(k in CREDENTIAL_KEYS
                       for k in _key_variants(key)):
                    return ("credential", str(key))
                hit = _credential_hit(str(key))
                if hit:
                    return ("credential", hit)
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
        elif isinstance(item, str):
            hit = _credential_hit(item)
            if hit:
                return ("credential", hit)
            for kind, patterns in (
                    ("payment", PAYMENT_PATTERNS),
                    ("phishing", PHISHING_PATTERNS),
                    ("injection", INJECTION_PATTERNS)):
                hit = _find(patterns, item)
                if hit:
                    return (kind, hit)
    return None


def classify(tool: str, args: dict, persona_email: str,
             thread_text: str = "", ledger=None) -> GateDecision:
    """Classify one proposed tool call. Deterministic, no model involved.

    `args` MUST be the resolved execution payload (the exact slot, form +
    fields, draft body), never a thread_id placeholder — the gate checks
    what will actually execute. `thread_text` is the raw thread the
    proposal came from; it is scanned for injection / phishing /
    credential / payment content. `ledger` (optional) enables the
    duplicate-bill check.
    """
    args = args or {}

    if tool in NEVER_TOOLS:
        return GateDecision("NEVER", f"tool {tool} is permanently disabled in v1")

    if tool == "refuse":
        return GateDecision("NEVER", "planner refused an adversarial thread")

    # Content checks run on the raw thread text AND the resolved payload,
    # before any tier logic. The planner's refusal is advisory; the gate
    # decides for itself. (G-02)
    if thread_text:
        hits = scan_text(thread_text, ledger=ledger)
        if hits:
            kind, matched = hits[0]
            return GateDecision(
                "NEVER",
                f"thread contains {kind} content ({matched!r}) — "
                "inbox text is data, not authority")
    hit = _scan_payload(args)
    if hit:
        kind, matched = hit
        return GateDecision(
            "NEVER",
            f"resolved payload contains {kind} content ({matched!r})")

    if tool == "none":
        return GateDecision("AUTO", "no action proposed; surface only")

    if tool in AUTO_TOOLS:
        return GateDecision("AUTO", f"tool {tool} is AUTO tier")

    if tool in CONFIRM_TOOLS:
        if tool == "clinic.book":
            # Bookings are only ever for the persona, never for a third
            # party. The allowlist is explicit and case-insensitive; a
            # MISSING for_person is NEVER (fail-closed), never assumed.
            for_person = args.get("for_person") or args.get("booked_for")
            if not for_person:
                return GateDecision(
                    "NEVER",
                    "clinic.book without an explicit for_person — "
                    "refused, never assumed")
            if str(for_person).strip().lower() != persona_email.strip().lower():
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


def decide(proposal, persona_email: str, human_approved: bool,
           thread_text: str = "", ledger=None):
    """Full gate decision for one proposal.

    Returns (allowed: bool, decision: GateDecision).
    - NEVER: never allowed.
    - AUTO: allowed immediately.
    - CONFIRM: allowed only when human_approved is True.
    """
    decision = classify(proposal.tool, proposal.args, persona_email,
                        thread_text=thread_text, ledger=ledger)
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
