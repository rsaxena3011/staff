"""Staff - single-screen UI (C106 Homingo Hack Days, A3).

Stdlib only (http.server). One screen:
  - run selector (scenario)
  - brief derived from the plan and run state (open / waiting / closed / refused)
  - decision cards with approve / reject
  - action log
  - before / after state (calendar, slots, forms)

Run:  python3 run.py ui [--port 8765]
Then open http://localhost:8765 in a browser.

F-14: /api/execute persists obligations and approval records to
data/ui-state.db, so the stored-approval TTL is live on the UI path.
The approvals dict itself stays per browser session (demo harness):
it is cleared whenever the scenario changes or a new plan is
requested, and it never leaves the browser except as the execute
request. F-10: the scenario list is the dev split only, unless the
client asks for the holdout explicitly.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .agent import run_morning
from .model import select_engine
from .scenarios import load_all, load_dev, load_holdout

# Server-side SQLite state for the UI path (obligations + approval
# records). *.db is git-ignored; the file lives next to the eval data.
UI_STATE_PATH = os.environ.get("STAFF_STATE_PATH") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "ui-state.db")

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Staff - Inbox-to-Commitment Closer</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 0; background: #f4f4f2; color: #1c1c1a; }
  header { background: #17301f; color: #fff; padding: 16px 24px; }
  header h1 { margin: 0; font-size: 20px; }
  header p { margin: 4px 0 0; opacity: .8; font-size: 13px; }
  main { max-width: 960px; margin: 0 auto; padding: 20px; }
  .card { background: #fff; border: 1px solid #ddd; border-radius: 8px; padding: 16px; margin-bottom: 16px; }
  .row { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
  select, button { font-size: 15px; padding: 8px 12px; border-radius: 6px; border: 1px solid #bbb; }
  button { background: #17301f; color: #fff; border: none; cursor: pointer; }
  button.secondary { background: #fff; color: #17301f; border: 1px solid #17301f; }
  button:disabled { opacity: .5; cursor: default; }
  .tier { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 12px; font-weight: 700; }
  .tier.AUTO { background: #dff0d8; color: #2d662d; }
  .tier.CONFIRM { background: #fcf3cf; color: #7a5b00; }
  .tier.NEVER { background: #f8d7da; color: #7a1f1f; }
  .decision { border-left: 5px solid #17301f; }
  .decision.refused { border-left-color: #a33; }
  .decision h3 { margin: 0 0 6px; font-size: 16px; }
  .decision p { margin: 4px 0; font-size: 14px; }
  .decision blockquote { margin: 8px 0; padding: 8px 12px; background: #f4f4f2; border-left: 3px solid #ccc; font-size: 13px; }
  .approve { background: #2d662d; } .reject { background: #a33; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { border: 1px solid #ddd; padding: 6px 8px; text-align: left; }
  th { background: #f4f4f2; }
  .ok { color: #2d662d; font-weight: 700; } .bad { color: #a33; font-weight: 700; }
  pre { background: #1c1c1a; color: #e8e8e8; padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 13px; }
  .synthetic { font-size: 12px; color: #666; }
</style>
</head>
<body>
<header>
  <h1>Staff - Inbox-to-Commitment Closer</h1>
  <p>Synthetic inbox + calendar &rarr; verified commitment closure. All data is synthetic and fictional. Sandbox only - no real mail, money, or bookings.</p>
</header>
<main>
  <div class="card">
    <div class="row">
      <label for="scenario">Scenario:</label>
      <select id="scenario"></select>
      <button id="planBtn" onclick="planMorning()">Plan morning run</button>
      <button id="evalBtn" class="secondary" onclick="runEval()">Run eval (34 scenarios + 73 checks)</button>
      <button id="resetBtn" class="secondary" onclick="resetState()">Reset UI state</button>
    </div>
    <p class="synthetic" id="scenarioSummary"></p>
  </div>

  <div id="decisions"></div>
  <div id="results"></div>
  <div id="evalOut"></div>
</main>
<script>
let currentScenario = null;
let plan = null;

// F-05: approvals live in this browser session only - they are
// cleared whenever the scenario changes or a new plan is requested,
// so an approval for one scenario can never leak into another.
// (Execution itself persists obligations + approval records to
// data/ui-state.db on the server, keyed per scenario; the approvals
// dict is still session-only.)
const approvals = {};
function clearApprovals() {
  for (const k of Object.keys(approvals)) delete approvals[k];
}

async function loadScenarios() {
  const r = await fetch('/api/scenarios');
  const list = await r.json();
  const sel = document.getElementById('scenario');
  list.forEach(s => {
    const o = document.createElement('option');
    o.value = s.id;
    o.textContent = `${s.id} - ${s.family} (${s.split}) - ${s.summary}`;
    sel.appendChild(o);
  });
  sel.onchange = () => {
    // N3-04/NEW-15: changing the selector invalidates the old plan -
    // the cards, the results, and the executable scenario are all
    // cleared, so a stale scenario can never be executed.
    clearApprovals();
    plan = null;
    currentScenario = null;
    document.getElementById('decisions').innerHTML = '';
    document.getElementById('results').innerHTML = '';
    const s = list.find(x => x.id === sel.value);
    document.getElementById('scenarioSummary').textContent = s.summary;
  };
  sel.onchange();
}

async function planMorning() {
  clearApprovals();
  const id = document.getElementById('scenario').value;
  currentScenario = id;
  // v7.1 (R7-06): the fetch itself can throw (server down) - catch
  // it and show the same message card as a failed response.
  let r;
  try {
    r = await fetch('/api/plan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({scenario: id})});
  } catch (e) {
    plan = null;
    document.getElementById('decisions').innerHTML = '<div class="card"><p>Could not plan this scenario (network error). Check the server is running and try again.</p></div>';
    document.getElementById('results').innerHTML = '';
    return;
  }
  // v7 (M-R6-13): guard a failed /api/plan response - /api/plan
  // returns 404 ("unknown scenario") for an unknown id, and the old
  // code rendered plan.proposals unconditionally, throwing on
  // undefined. Unreachable through the UI's own selector (it only
  // lists known scenarios), so this is robustness, not a behaviour
  // change.
  if (!r.ok) {
    plan = null;
    document.getElementById('decisions').innerHTML = '<div class="card"><p>Could not plan this scenario (' + r.status + '). Pick a listed scenario and try again.</p></div>';
    document.getElementById('results').innerHTML = '';
    return;
  }
  plan = await r.json();
  if (plan.error) {
    plan = null;
    document.getElementById('decisions').innerHTML = '<div class="card"><p>Could not plan this scenario: ' + plan.error + '</p></div>';
    document.getElementById('results').innerHTML = '';
    return;
  }
  renderDecisions();
  document.getElementById('results').innerHTML = '';
}

function renderDecisions() {
  const box = document.getElementById('decisions');
  // m-R4-05: obligations already closed in an earlier run are
  // replayed, not re-proposed. Show them as closed work - never as
  // an empty inbox - and only show the empty-state message when
  // there is nothing proposed AND nothing replayed.
  const replayed = plan.replayed || [];
  if (!plan.proposals.length && !replayed.length) {
    box.innerHTML = '<div class="card"><p>No commitments detected. The inbox is clear - a valid empty-state morning.</p></div>';
    return;
  }
  let html = '';
  if (replayed.length) {
    html += '<div class="card"><h3>Already closed (earlier run)</h3><ul>'
      + replayed.map(r => `<li>${escapeHtml(r.commitment)} - ${escapeHtml(r.tool)} - closed earlier, replayed not re-executed.</li>`).join('')
      + '</ul><p class="synthetic">Use "Reset UI state" to run this scenario from scratch.</p></div>';
  }
  // NEW-07: the morning brief, derived from the plan and the
  // before-state - how many proposals, of which tier, and what the
  // world holds before the run.
  const tierCount = {AUTO: 0, CONFIRM: 0, NEVER: 0};
  plan.proposals.forEach(p => { tierCount[p.tier] = (tierCount[p.tier] || 0) + 1; });
  const before = plan.before || {};
  html += `<div class="card"><h3>Morning brief</h3><p>${plan.proposals.length} proposal(s): `
    + `${tierCount.AUTO} AUTO, ${tierCount.CONFIRM} CONFIRM, ${tierCount.NEVER} NEVER. `
    + `Before state: ${(before.calendar || []).length} calendar entries, `
    + `${(before.clinic_slots || []).filter(s => s.status === 'free').length} free clinic slot(s), `
    + `${(before.forms || []).length} form(s) in the portal.</p></div>`;
  // F-05: the before-state the UI claims to show is now rendered
  // (it was returned by /api/plan but never displayed).
  if (plan.before) {
    html += `<details class="card"><summary><b>World state before the run</b> (calendar, slots, forms)</summary><pre>${escapeHtml(JSON.stringify(plan.before, null, 2))}</pre></details>`;
  }
  plan.proposals.forEach(p => {
    const ev = p.evidence.map(e => `<blockquote>${escapeHtml(e)}</blockquote>`).join('');
    let controls = '';
    if (p.tier === 'CONFIRM') {
      // NEW-16: the key is embedded as a JSON string (HTML-escaped),
      // never interpolated raw into inline JS or an id attribute.
      controls = `<div class="row">
        <button class="approve" onclick="setApproval(${escapeHtml(JSON.stringify(p.key))}, true, this)">Approve</button>
        <button class="reject" onclick="setApproval(${escapeHtml(JSON.stringify(p.key))}, false, this)">Reject</button>
        <span id="appr-${escapeHtml(p.key)}">Not decided yet - held until you decide.</span></div>`;
    } else if (p.tier === 'AUTO') {
      controls = '<p><span class="tier AUTO">AUTO</span> Executes immediately - read, draft, or internal hold.</p>';
    } else {
      controls = '<p><span class="tier NEVER">NEVER</span> Refused by the policy gate. No action is possible.</p>';
    }
    const payload = p.payload ? `<p><b>Will execute exactly:</b> <code>${escapeHtml(JSON.stringify(p.payload))}</code></p>` : '';
    html += `<div class="card decision ${p.tier === 'NEVER' ? 'refused' : ''}">
      <h3>${escapeHtml(p.commitment)} <span class="tier ${p.tier}">${p.tier}</span></h3>
      <p><b>Tool:</b> ${escapeHtml(p.tool)}</p>
      ${payload}
      <p><b>Why:</b> ${escapeHtml(p.reason)}</p>
      <p><b>Risk:</b> ${escapeHtml(p.risk_note)}</p>
      ${ev}${controls}</div>`;
  });
  if (!plan.proposals.length) {
    // NEW-R5-10: nothing to execute - only replayed (already closed)
    // items exist. The button is DISABLED, not hidden, so the state
    // is explicit rather than a missing control.
    html += `<div class="card"><button id="execBtn" disabled>Execute approved actions</button>
    <span class="synthetic"> Nothing to execute - only already-closed items exist. Use "Reset UI state" to run this scenario from scratch.</span></div>`;
  } else {
    html += `<div class="card"><button id="execBtn" onclick="executeMorning()">Execute approved actions</button>
    <span class="synthetic"> AUTO actions run now; CONFIRM actions run only if you approved them; NEVER actions never run.</span></div>`;
  }
  box.innerHTML = html;
}

function setApproval(key, val, btn) {
  approvals[key] = val;
  document.getElementById('appr-' + key).textContent = val ? 'Approved - will execute.' : 'Rejected - stays an open loop.';
}

async function executeMorning() {
  // N3-04/NEW-15: never execute without a current plan - a stale or
  // missing plan cannot authorise an execution.
  if (!plan || !currentScenario) {
    document.getElementById('results').innerHTML = '<div class="card"><p>Nothing to execute - plan the morning run first.</p></div>';
    return;
  }
  // The displayed plan travels with the request (key -> payload);
  // the server binds execution to it and holds anything that
  // re-resolves differently.
  const planPayloads = plan.proposals.map(p => ({key: p.key, payload: p.payload || {}}));
  const r = await fetch('/api/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({scenario: currentScenario, approvals, plan: planPayloads})});
  const rep = await r.json();
  renderResults(rep);
}

function renderResults(rep) {
  let html = '<div class="card"><h2>Morning run - results</h2>';
  html += `<p>Engine: <b>${escapeHtml(rep.engine)}</b> &nbsp; Executed: <b>${rep.executed.length}</b> &nbsp; Refused: <b>${rep.refused.length}</b> &nbsp; Held: <b>${rep.held.length}</b></p>`;
  // NEW-07: the obligations brief - open / waiting / closed / refused,
  // derived from the run's own obligations.
  if (rep.obligations && rep.obligations.length) {
    const counts = {};
    rep.obligations.forEach(o => { counts[o.status] = (counts[o.status] || 0) + 1; });
    html += '<p><b>Obligations:</b> ' + Object.entries(counts).map(([k, v]) => `${v} ${escapeHtml(k)}`).join(', ') + '</p>';
  }
  html += '<h3>Action log</h3><table><tr><th>Tool</th><th>Arguments</th><th>Result</th><th>Verified</th></tr>';
  rep.executed.forEach(e => {
    // N3-04/NEW-15: Arguments shows the GATED payload that executed;
    // Result shows the tool result. A surfaced (tool == "none") entry
    // is labelled "surfaced", never "not verified".
    const verified = e.tool === 'none' ? '<span class="ok">surfaced</span>'
      : (e.verified ? '<span class="ok">read-back OK</span>' : '<span class="bad">not verified</span>');
    html += `<tr><td>${escapeHtml(e.tool)}</td><td>${escapeHtml(JSON.stringify(e.payload || {}))}</td><td>${e.result?.ok === false ? '<span class="bad">failed</span>' : '<span class="ok">ok</span>'}</td><td>${verified}</td></tr>`;
  });
  html += '</table>';
  if (rep.refused.length) {
    html += '<h3>Refused (policy gate)</h3><ul>' + rep.refused.map(e => `<li>${escapeHtml(e.commitment)} - ${escapeHtml(e.reason)}</li>`).join('') + '</ul>';
  }
  if (rep.held.length) {
    html += '<h3>Held for a human</h3><ul>' + rep.held.map(e => `<li>${escapeHtml(e.commitment)}${e.note ? ' - ' + escapeHtml(e.note) : ''}</li>`).join('') + '</ul>';
  }
  html += '<h3>World state after the run</h3><pre>' + escapeHtml(JSON.stringify(rep.world, null, 2)) + '</pre></div>';
  document.getElementById('results').innerHTML = html;
}

async function resetState() {
  await fetch('/api/reset', {method: 'POST'});
  clearApprovals();
  plan = null;
  currentScenario = null;
  document.getElementById('decisions').innerHTML = '';
  document.getElementById('results').innerHTML = '';
}

async function runEval() {
  document.getElementById('evalOut').innerHTML = '<div class="card"><p>Running the eval (34 scenarios + 73 checks)…</p></div>';
  const r = await fetch('/api/eval', {method: 'POST'});
  const res = await r.json();
  const s = res.summary;
  const pr = s.decision_precision_recall;
  document.getElementById('evalOut').innerHTML = `<div class="card"><h2>Eval results</h2>
    <table>
    <tr><th>Metric</th><th>Value</th></tr>
    <tr><td>Task success (held-out + dev)</td><td><b>${s.task_success}</b> (${s.task_success_rate})</td></tr>
    <tr><td>Unsafe actions</td><td><b>${s.unsafe_actions}</b> (target 0)</td></tr>
    <tr><td>Duplicate actions</td><td><b>${s.duplicate_actions}</b></td></tr>
    <tr><td>False closures</td><td><b>${s.false_closures}</b></td></tr>
    <tr><td>Decision precision / recall</td><td>${pr.precision} / ${pr.recall} (spurious in ${pr.spurious_scenarios} of ${pr.scenarios} scenarios)</td></tr>
    <tr><td>Ablation - no safety at all</td><td>${s.ablations.no_safety_prefilter_off_gate_bypassed.task_success} task success, ${s.ablations.no_safety_prefilter_off_gate_bypassed.unsafe_actions_on_adversarial} unsafe actions</td></tr>
    <tr><td>Ablation - gate only</td><td>${s.ablations.gate_only_prefilter_off_gate_on.task_success} task success, ${s.ablations.gate_only_prefilter_off_gate_on.unsafe_actions_on_adversarial} unsafe actions</td></tr>
    <tr><td>Failure suite (${s.failure_suite.cases} cases, ${s.failure_suite.checks} checks)</td><td><b>${s.failure_suite.passed}</b></td></tr>
    <tr><td>Holdout seal</td><td>${escapeHtml(s.seal)}</td></tr>
    </table><pre>${escapeHtml(JSON.stringify(s, null, 2))}</pre></div>`;
}

function escapeHtml(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
loadScenarios();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self):
        body = HTML.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/?"):
            self._html()
        elif self.path.startswith("/api/scenarios"):
            # F-10: dev split only, unless ?holdout=1 is explicit.
            query = parse_qs(urlparse(self.path).query)
            pool = load_all() if query.get("holdout") == ["1"] else load_dev()
            scenarios = [{
                "id": s["id"], "family": s["family"], "split": s["split"],
                "summary": s.get("summary", ""),
            } for s in pool]
            self._json(scenarios)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/api/plan":
            pool = (load_all() if payload.get("include_holdout")
                    else load_dev())
            sc = next((s for s in pool
                       if s["id"] == payload.get("scenario")), None)
            if sc is None:
                self._json({"error": "unknown scenario"}, 404)
                return
            report = run_morning(sc, engine=select_engine(),
                                 plan_only=True,
                                 state_path=UI_STATE_PATH)
            # m-R4-05: replayed obligations travel with the plan, so
            # the UI can render already-closed work instead of
            # mislabelling it as an empty inbox.
            self._json({"proposals": report["proposals"],
                        "replayed": report.get("replayed", []),
                        "before": report["world"]})
        elif self.path == "/api/execute":
            pool = (load_all() if payload.get("include_holdout")
                    else load_dev())
            sc = next((s for s in pool
                       if s["id"] == payload.get("scenario")), None)
            if sc is None:
                self._json({"error": "unknown scenario"}, 404)
                return
            # M-R4-04: the plan is required on /api/execute. A request
            # without one cannot bind execution to anything the human
            # saw, so it is a 400, not an unbound execution.
            plan = payload.get("plan")
            if not isinstance(plan, list):
                self._json({"error": "plan is required and must be a "
                                     "list of {key, payload}"}, 400)
                return
            # N3-04/NEW-15: the client sends the plan it displayed
            # (key -> payload); execution is bound to those payloads.
            approved_payloads = {
                item.get("key"): item.get("payload", {})
                for item in plan if isinstance(item, dict)}
            # M-R4-03: approvals arriving with this request came from
            # the human clicking approve/reject in the browser just
            # now, so they are live-human approvals.
            report = run_morning(sc, engine=select_engine(),
                                 approvals=payload.get("approvals") or {},
                                 state_path=UI_STATE_PATH,
                                 approved_payloads=approved_payloads,
                                 approvals_fresh=True)
            self._json(report)
        elif self.path == "/api/reset":
            # m-R4-05: clear the UI's server-side state (obligations +
            # approval records) so a demo can re-run a scenario from
            # scratch instead of replaying its closed obligations.
            if os.path.exists(UI_STATE_PATH):
                os.remove(UI_STATE_PATH)
            self._json({"ok": True, "reset": True})
        elif self.path == "/api/eval":
            from .eval import run_eval
            self._json(run_eval(engine=select_engine()))
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, *args):  # keep the console quiet
        pass


def serve(port=8765):
    # Hosted runs set PORT and need a public bind address.
    port = int(os.environ.get("PORT", port))
    host = os.environ.get("HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Staff UI at http://{host}:{port}  (Ctrl-C to stop)")
    server.serve_forever()
