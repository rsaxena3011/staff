# How Staff would connect to real systems

The statement (A3) requires showing how the mock world would connect to real
systems: "Where the real data is private, build with sample data and show how
it would connect." This document is that showing. Nothing here is built yet —
these are adapter contracts, and the policy gate applies to them unchanged.

## The seam

`SimOffice` is one implementation of a `World` interface. The agent, the
policy gate, and the eval harness only ever talk to the interface:

```
World (interface)
  search_inbox(query) -> threads
  get_thread(thread_id) -> thread
  get_calendar(day) -> events
  clinic_slots(day) -> free slots
  get_form(form_id) -> form
  get_ledger() -> bills (read-only)
  book_clinic(slot_id, thread_id, idem_key) -> booking
  submit_form(form_id, fields, thread_id, idem_key) -> receipt
  create_followup_task / create_calendar_hold / create_reply_draft
  get_action_status(action_id) -> verification
```

A real adapter implements the same methods against a real API. The agent
does not know or care which implementation is behind the interface.

## Adapters (contracts, not built)

### GmailWorld — mail
- `search_inbox` / `get_thread` over the Gmail API, read-only scopes
  (`gmail.readonly`). No send scope in v1: drafts are created with the
  Gmail drafts API and never sent by the agent. Sending stays a human
  action in the Gmail UI.
- The policy gate's NEVER tier applies identically: an injected instruction
  in a real mail is still data, not authority.

### CalendarWorld — calendar
- `get_calendar` / `create_calendar_hold` over Google Calendar
  (`calendar.events`, read + write to the user's own calendar only).
  Holds are ordinary events with a `staff-hold` marker, reversible by
  deleting the event.

### ClinicWorld — appointments
- `clinic_slots` / `book_clinic` over a clinic booking API. Booking stays
  CONFIRM tier: the agent proposes a slot, the human approves, the adapter
  books. The adapter must support idempotency keys so a retry never
  double-books. Cancellation is out of scope for v1.

### PortalWorld — forms
- `get_form` / `submit_form` over a form provider's API. Submission stays
  CONFIRM tier and sandbox-first: the v1 adapter targets a test/sandbox
  endpoint. A production endpoint would need the same approval flow plus
  a receipt read-back (`get_action_status` over the provider's submission
  status API).

### LedgerWorld — bills (read-only)
- `get_ledger` over a bank/statement export (read-only). There is NO pay
  adapter in v1, by design. A future pay adapter would sit behind the
  NEVER tier for unknown payees and over-cap amounts, and behind CONFIRM
  with an explicit amount cap for known payees — and it would need its
  own adversarial test suite before it shipped.

## What does not change

- The agent loop (read → detect → propose → gate → approve → execute →
  verify → persist).
- The 3-tier policy gate and its NEVER list.
- The eval harness: the same 30 scenarios run against a real adapter in
  "recorded" mode (responses cached, labelled as replays, never presented
  as live runs).
- The synthetic-data rule: real adapters never run against a real person's
  inbox in a demo or a public repo. Demos use the mock world.
