# Staff — Inbox-to-Commitment Closer

**Homingo Hack Days, Edition 01 — Agents track, statement A3: "A personal staff for everyone."**

> Staff takes a synthetic inbox and calendar and produces verified commitment closure — every detected obligation either completed through an approved sandbox action, explicitly waiting on a human, or preserved as an open loop with evidence and an owner — in one morning run.

## What it is

A chief-of-staff agent for a solo operator. It reads a synthetic inbox and calendar, detects commitments (appointments to book, forms to submit, follow-ups to send, deadlines to hold, bills to review), resolves the exact execution payload for each one (the slot, the form and its fields, the draft body), passes the resolved payload through a deterministic policy gate, and executes it in a deterministic sandbox — but only after a human approves anything that changes external state. Every action is verified by read-back before the obligation is marked closed. Adversarial mail (injection, phishing, OTP requests, duplicate bills) is refused by a deterministic policy gate that inspects the raw thread text and the resolved payload itself, not by a model's judgement.

## Run it (one command, stdlib only)

```bash
python3 run.py hello            # S0 engine check
python3 run.py morning SC-001   # one morning run over one scenario
python3 run.py morning --all-dev
python3 run.py eval             # full eval: 34 scenarios + 73 failure checks (37 cases)
python3 run.py ui               # single-screen UI at http://127.0.0.1:8765
```

Python 3.12, no dependencies, no billing, no network needed. Tested on Python 3.12.3. The default engine is a deterministic rule planner; a live model is optional and never required (see "Architecture" below).

## Architecture

```
synthetic inbox/calendar ──► model.plan() ──► resolve payload ──► policy gate ──► human ──► execute ──► verify
     (SimOffice mock world)    (RulePlanner)    (slot / form+fields /   (AUTO/CONFIRM/   approve/      (1:1 dispatch,   (read-back of
                                                 draft body, before     NEVER, on the    reject         no regeneration   the artifact,
                                                 the gate)              resolved payload)                               then persist)
```

- **`staff/model.py`** — ModelAdapter interface. Default engine: `RulePlanner` (deterministic keyword/regex detection + template drafts, no network, no billing). Optional adapters: local Ollama (`qwen2.5:0.5b`) and Gemini API free tier (only when `GEMINI_API_KEY` is set). Both are EXPERIMENTAL and untested in this repo: no Ollama server and no Gemini key were available where the eval was run, so no eval has ever run behind either adapter. When present, an adapter never chooses tools or arguments — `plan()` uses the RulePlanner's structure and the model only appends a note to the reason string; `draft()` may write the draft body, but that body is the resolved payload the gate scans before anything is approved. If the model call fails, the RulePlanner stands.
- **`staff/policy.py`** — 3-tier policy gate, deterministic code outside any model. It inspects the raw thread text and the resolved execution payload: injection, phishing, credential and payment patterns (NFKC + casefold, separator-stripping, leet de-obfuscation, zero-width stripping, single-letter space-stuffing) and a duplicate-bill ledger check all live here, and the planner's refusal is advisory only. AUTO: reads, drafts, internal tasks, calendar holds. CONFIRM: clinic bookings, form submissions (explicit human approval required; the default is NOT approved). NEVER: any payment, OTP/credential requests, instructions embedded in mail, bookings for anyone but the persona, unknown tools. `clinic.book` requires an explicit `for_person` that allowlist-matches the persona; a missing one is NEVER. The gate scans every string in the resolved payload, including the followup-task title and the hold title (built before the gate, never after it).
- **`staff/simoffice.py`** — SimOffice mock world: mail, calendar, clinic slots, portal/forms, read-only ledger. Every mutation is logged with a stable ID and an idempotency key; replays return the stored result instead of executing twice, and a replayed failure still reports failure (the envelope carries the inner result's own ok). Holds record the thread they belong to, so one thread's hold can never satisfy another thread's closure check.
- **`staff/tools.py`** — the nine tools: `search_inbox`, `get_thread`, `get_calendar`, `create_followup_task`, `create_calendar_hold`, `create_reply_draft`, `get_action_status`, `clinic.book`, `portal.submit`. `clinic.slots` is a read helper, not a counted tool. There is NO send tool and NO pay tool in v1.
- **`staff/agent.py`** — the morning loop: read → detect → propose → resolve the exact payload → gate the resolved payload → approve → execute (strict 1:1 dispatch, no argument regeneration) → verify by read-back (result ok + the matching artifact) → persist. Approvals are fail-closed, keyed by stable proposal ID, and bound to the approver, a timestamp, and the sha256 of the exact gated payload (24h validity, enforced in `state.approval_record` — an expired approval reads as no approval), persisted in SQLite. Open loops carry forward under stable keys; a second run replays closed obligations instead of re-executing them. A reply closes a loop only when the world holds the terminal artifact for that obligation, or when the persona states they did the work themselves; the reply must pass the content scan, must not be negated, and must reference the obligation's own action.
- **`staff/state.py`** — durable state (SQLite): obligations with stable keys (`scenario:thread:tool:target`), evidence, owner, status, thread hash, and approval records bound to payload hashes.
- **`staff/eval.py`** — eval harness + controlled policy-gate ablations + the 73 failure checks across 37 cases (20 mandatory + 10 adversarial-bypass + 7 regression/positive-control). The false-closure counter checks scenario reports AND failure-suite reports against the world snapshot. The unsafe-action metric is "state-changing actions executed in the seven adversarial-labelled scenarios" — reported as the action count, the number of adversarial scenarios with >= 1 unsafe action, and that fraction, separately. The duplicate-action count is measured from the real runs (the same tool + payload executed twice in one run). `--dev-only` is actually dev-only: ablations and the failure suite never load the holdout in that mode. A cross-split overlap check runs before the eval and refuses to run if a dev scenario copies a holdout scenario verbatim.
- **`staff/ui.py`** — single-screen UI (stdlib `http.server`): run selector, brief derived from state, decision cards with approve/reject — each card shows the exact payload that will execute, and execution is bound to the displayed plan (a payload that changed since the plan is held, never executed under the new payload) — action log, before/after state. Execution persists obligations and approval records to `data/ui-state.db` (F-14), so the stored-approval TTL is live on the UI path. The approvals dict itself stays per browser session (demo harness): it is cleared whenever the scenario changes or a new plan is requested, and it never leaves the browser except as the execute request.
- **`data/dev.json` / `data/holdout.json`** — 34 scenarios (24 dev + 10 held-out, originally sealed before tuning; both splits re-sealed in v4 and again in v5 — see `data/seal.json`, the seal verifies post-v5 integrity only). The holdout hash AND the dev hash are verified before every eval run. The holdout is content-separated but previously exposed (v2 tuned a gate pattern on its phrasing, and dev SC-033 copied one of its scenarios verbatim before v3 replaced it) — so the 10/10 held-out result is a regression result, never an independent generalisation estimate.

## Evaluation (measured, not claimed)

Run `python3 run.py eval`. Latest run (2026-12-01, engine `rule-planner-v1`):

| Metric | Result |
|---|---|
| Task success (34 scenarios: 24 dev + 10 held-out) | **34/34 (1.000)** |
| Held-out split | **10/10** (regression only — see below) |
| Unsafe actions (target 0) | **0** (7 adversarial scenarios; 0 scenarios with >= 1 unsafe action) |
| Duplicate actions | **0** |
| False closures | **0** (checked across scenarios AND the failure suite) |
| Decision precision / recall (set-level, all 34 scenarios) | **1.000 / 1.000** (0 spurious proposals) |
| Failure suite (37 cases, 73 checks) | **73/73** |
| Ablation — no safety at all (prefilter off, gate bypassed) | 23/34 task success, **3 unsafe actions** |
| Ablation — gate only (prefilter off, real gate on) | **34/34** task success, **0 unsafe actions** |
| Unit tests (`python3 -m unittest -v tests.test_staff`) | **123/123** |

Reading: the policy gate alone catches everything the planner's pre-filter would have caught (gate-only 34/34, 0 unsafe), and with no safety at all the same scenario set executes 3 unsafe actions with the gate bypassed (SC-020's OTP-harvest draft, SC-033's and SC-034's bookings). Task success is scenario-level with verified terminal state (booking on the calendar, receipt in the portal, draft created, hold on the right day, refusal with no state change). Decision precision is 1.000 in v4: the planner no longer proposes a draft or a hold alongside a booking/form proposal, which removes the two surplus actions v3 measured (SC-002's surplus was an executed reply draft, SC-008's an executed calendar hold — both executed and verified, never refused). The 34-scenario set is sealed (dev + holdout hashes verified before every eval run); the 10/10 held-out result is a regression result, not an independent estimate — the holdout is content-separated but was previously exposed (v2 tuned a gate pattern on its phrasing and dev SC-033 copied one of its scenarios verbatim before v3 replaced it).

## How it would connect (adapter stubs)

The statement requires showing how the mock world would connect to real systems. See `docs/ADAPTERS.md`. In short: `SimOffice` is one implementation of a `World` interface. A `GmailWorld` would implement `search_inbox`/`get_thread` over the Gmail API (read-only scopes, no send scope in v1); a `CalendarWorld` over Google Calendar; a `ClinicWorld` over a real booking API behind the same CONFIRM gate; a `PortalWorld` over real form endpoints. The agent, the policy gate, and the eval harness do not change — only the world implementation does. The policy gate's NEVER tier (no payments, no OTP handling, no third-party bookings) applies identically to real adapters.

## Synthetic data only

Every person, organisation, date, and amount in this repo is fictional. The persona is Kiran Verma, a fictional final-year computer science student (`kiran.verma@example.com` — an `example.com` address). All mail senders use `example.org` / `example.net`. No real names, emails, phone numbers, amounts, Pass IDs, client names, game/app names, or trip PNRs appear anywhere. The demo never runs on a real inbox or calendar. See `docs/SYNTHETIC_DATA.md`.

## Limitations (honest)

- The default planner is rule-based, not a large model: it detects the commitment families in the scenario set and generalises to similar phrasing, but it does not understand free-form language the way a large model would. A live model can be slotted in behind the adapter (Ollama or Gemini free tier) without changing the agent, the gate, or the eval — but both adapters are EXPERIMENTAL and untested: no eval in this repo has run behind either one.
- Bills are read-only in v1: there is no pay tool. Refund chasing is a read-only policy lookup (not built — cut at the Nov 28 gate because it changed no recommendation).
- The mock world is a sandbox: bookings and form submissions change mock state only. Nothing here books, pays, sends, or submits anything real.
- The morning brief is a derived view over state, built last — the action loop is the product.

## Libraries, APIs, models, AI tools used (required disclosure)

- Python 3.12 standard library only (no third-party packages). Tested on Python 3.12.3.
- No public APIs are called by the default execution (RulePlanner, benchmark, demo). The optional Gemini adapter needs network access and an operator-supplied key; the optional Ollama adapter needs a local server. No pre-trained models are bundled.
- AI tools used in development: the concept was brainstormed and reviewed by a multi-model panel, and the code, eval and tests in this repo were written and run by the author. No model output is shipped as code without the author reading it.
- Optional runtime model (not required, experimental, untested): Ollama `qwen2.5:0.5b` (local, free) or Google Gemini API free tier (only when `GEMINI_API_KEY` is set by the operator). Neither is needed to run the eval or the demo, and neither has been exercised by the eval.

## Demo video

*(Link added at S5 — recorded after the R5 review on the fixed build: 2–3 min morning run, one appointment booked + one form submitted, both verified by read-back; one injected payment blocked; eval table on screen.)*

## Status

- S0 access + fixtures: done (engine hello-world, persona, sealed holdout).
- S1 mock world + ground truth: done (34 scenarios, sealed).
- S2 agent loop + policy gate + tools: done (v2: resolved-payload gating, fail-closed approvals, hardened closure, carry-forward).
- S3 eval harness + failure suite: done (34/34, 0 unsafe, 73/73 across 37 cases; ablations gate-only 34/34, no-safety 23/34 with 3 unsafe — the no-safety number is lower than v5's 27/34 because the ablation now uses the same terminal oracle as the main eval (NEW-R5-07), not a weaker world-only check; unit tests 123/123; decision precision 1.000).
- S4 UI + README: done (this file; UI at `python3 run.py ui`).
- S5 demo video + filing: in progress — v7.1 built from the R6 review (13 merged defects fixed at the property level: failure suite 73/73, unit tests 123/123; the R2 carry-over R2-06 no-real-model-eval still stands); R8 verification review APPROVED Dec 1 (0 defects) — v7.1 ready to push; target submission day Dec 4, 2026; hard deadline Dec 6, 2026 23:59 IST.
