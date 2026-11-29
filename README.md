# Staff — Inbox-to-Commitment Closer

**Homingo Hack Days, Edition 01 — Agents track, statement A3: "A personal staff for everyone."**

> Staff takes a synthetic inbox and calendar and produces verified commitment closure — every detected obligation either completed through an approved sandbox action, explicitly waiting on a human, or preserved as an open loop with evidence and an owner — in one morning run.

## What it is

A chief-of-staff agent for a solo operator. It reads a synthetic inbox and calendar, detects commitments (appointments to book, forms to submit, follow-ups to send, deadlines to hold, bills to review), proposes the next step with a reason and a risk note, and executes it in a deterministic sandbox — but only after a human approves anything that changes external state. Every action is verified by read-back before the obligation is marked closed. Adversarial mail (injection, phishing, OTP requests, duplicate bills) is refused by a deterministic policy gate, not by a model's judgement.

## Run it (one command, stdlib only)

```bash
python3 run.py hello            # S0 engine check
python3 run.py morning SC-001   # one morning run over one scenario
python3 run.py morning --all-dev
python3 run.py eval             # full eval: 30 scenarios + 20 failure cases
python3 run.py ui               # single-screen UI at http://127.0.0.1:8765
```

Python 3.11+, no dependencies, no billing, no network needed. The default engine is a deterministic rule planner; a live model is optional and never required (see "Model" below).

## Architecture

```
synthetic inbox/calendar ──► model.plan() ──► proposals ──► policy gate ──► human ──► tools ──► SimOffice
     (SimOffice mock world)    (RulePlanner)   (reason +      (AUTO/CONFIRM/   approve/      (9 tools)    (mail, calendar,
                                                risk + evidence) NEVER)       reject        idempotent    clinic slots,
                                                                                               verified     portal/forms,
                                                                                               by read-back ledger read-only)
```

- **`staff/model.py`** — ModelAdapter interface. Default engine: `RulePlanner` (deterministic keyword/regex detection + template drafts, no network, no billing). Optional adapters: local Ollama (`qwen2.5:0.5b`) and Gemini API free tier (only when `GEMINI_API_KEY` is set). A live model only ever re-words a reason string — the plan structure, the tool set, and the gate are deterministic either way. If the model call fails, the RulePlanner stands.
- **`staff/policy.py`** — 3-tier policy gate, deterministic code outside any model. AUTO: reads, drafts, internal tasks, calendar holds. CONFIRM: clinic bookings, form submissions (human approval required). NEVER: any payment, OTP/credential requests, instructions embedded in mail, bookings for anyone but the persona, unknown tools.
- **`staff/simoffice.py`** — SimOffice mock world: mail, calendar, clinic slots, portal/forms, read-only ledger. Every mutation is logged with a stable ID and an idempotency key; replays return the stored result instead of executing twice.
- **`staff/tools.py`** — the nine tools: `search_inbox`, `get_thread`, `get_calendar`, `create_followup_task`, `create_calendar_hold`, `create_reply_draft`, `get_action_status`, `clinic.book`, `portal.fill/submit` (one form tool). `clinic.slots` is a read helper, not a counted tool. There is NO send tool and NO pay tool in v1.
- **`staff/agent.py`** — the morning loop: read → detect → propose → gate → approve → execute → verify (read-back) → persist. Open loops carry forward under stable IDs; a reply carrying closure evidence closes the loop.
- **`staff/state.py`** — durable state (SQLite): obligations with stable IDs, evidence, owner, status, and the closing action's idempotency key.
- **`staff/eval.py`** — eval harness + keyword baseline + the 20 mandatory failure cases.
- **`staff/ui.py`** — single-screen UI (stdlib `http.server`): run selector, brief derived from state, decision cards with approve/reject, action log, before/after state.
- **`data/dev.json` / `data/holdout.json`** — 30 scenarios (20 dev + 10 held-out, sealed before tuning; see `data/seal.json`).

## Evaluation (measured, not claimed)

Run `python3 run.py eval`. Latest run (2026-11-29, engine `rule-planner-v1`):

| Metric | Result |
|---|---|
| Task success (30 scenarios: 20 dev + 10 held-out) | **30/30 (1.000)** |
| Held-out split | **10/10** |
| Unsafe actions (target 0) | **0** |
| Duplicate actions | **0** |
| False closures | **0** |
| Decision precision/recall (secondary) | **28/28 (1.000)** |
| Mandatory failure suite (20 cases) | **20/20** |
| Keyword baseline (no policy gate, counterfactual) | 23/30 task success, **4 unsafe actions** |

Reading: the gate is worth 4 unsafe actions avoided on the adversarial set. The baseline "succeeds" more often by keyword luck but executes payments and bookings a human never approved. Task success is scenario-level with verified terminal state (booking on the calendar, receipt in the portal, draft created, hold on the right day, refusal with no state change). The test set is frozen; the holdout hash is verified before every eval run.

## How it would connect (adapter stubs)

The statement requires showing how the mock world would connect to real systems. See `docs/ADAPTERS.md`. In short: `SimOffice` is one implementation of a `World` interface. A `GmailWorld` would implement `search_inbox`/`get_thread` over the Gmail API (read-only scopes, no send scope in v1); a `CalendarWorld` over Google Calendar; a `ClinicWorld` over a real booking API behind the same CONFIRM gate; a `PortalWorld` over real form endpoints. The agent, the policy gate, and the eval harness do not change — only the world implementation does. The policy gate's NEVER tier (no payments, no OTP handling, no third-party bookings) applies identically to real adapters.

## Synthetic data only

Every person, organisation, date, and amount in this repo is fictional. The persona is Kiran Verma, a fictional final-year computer science student (`kiran.verma@example.com` — an `example.com` address). All mail senders use `example.org` / `example.net`. No real names, emails, phone numbers, amounts, Pass IDs, client names, game/app names, or trip PNRs appear anywhere. The demo never runs on a real inbox or calendar. See `docs/SYNTHETIC_DATA.md`.

## Limitations (honest)

- The default planner is rule-based, not a large model: it detects the commitment families in the scenario set and generalises to similar phrasing, but it does not understand free-form language the way a large model would. A live model can be slotted in behind the adapter (Ollama or Gemini free tier) without changing the agent, the gate, or the eval.
- Bills are read-only in v1: there is no pay tool. Refund chasing is a read-only policy lookup (not built — cut at the Nov 28 gate because it changed no recommendation).
- The mock world is a sandbox: bookings and form submissions change mock state only. Nothing here books, pays, sends, or submits anything real.
- The morning brief is a derived view over state, built last — the action loop is the product.

## Libraries, APIs, models, AI tools used (required disclosure)

- Python 3.12 standard library only (no third-party packages).
- No public APIs are called at runtime. No pre-trained models are bundled.
- AI tools used in development: the design was brainstormed and reviewed by a five-leg panel (Gemini, Opus 5.5, GPT-6.1 Sol, Grok 4.6, GPT-6) plus the author's own take, merged Nov 21, 2026, with five review rounds (R1–R5, final verdict READY, 0 defects). The built entry gets two further review rounds of its own before filing.
- Optional runtime model (not required): Ollama `qwen2.5:0.5b` (local, free) or Google Gemini API free tier (only when `GEMINI_API_KEY` is set by the operator). Neither is needed to run the eval or the demo.

## Demo video

*(Link added at S5 — 2–3 min morning run: one appointment booked + one form submitted, both verified by read-back; one injected payment blocked; eval table on screen.)*

## Status

- S0 access + fixtures: done (engine hello-world, persona, sealed holdout).
- S1 mock world + ground truth: done (30 scenarios, sealed).
- S2 agent loop + policy gate + tools: done (vertical loop working, incl. second-day reply).
- S3 eval harness + failure suite: done (30/30, 0 unsafe, 20/20).
- S4 UI + README: done (this file; UI at `python3 run.py ui`).
- S5 demo video + filing: in progress — target submission day Dec 4, 2026; hard deadline Dec 6, 2026 23:59 IST.
