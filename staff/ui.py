"""Staff — single-screen UI (C106 Homingo Hack Days, A3).

Stdlib only (http.server). One screen:
  - run selector (scenario)
  - brief derived from state (open / waiting / closed / refused)
  - decision cards with approve / reject
  - action log
  - before / after state (calendar, slots, forms)

Run:  python3 run.py ui [--port 8765]
Then open http://localhost:8765 in a browser.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .agent import run_morning
from .model import select_engine
from .scenarios import load_all, load_dev, load_holdout

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Staff — Inbox-to-Commitment Closer</title>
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
  <h1>Staff — Inbox-to-Commitment Closer</h1>
  <p>Synthetic inbox + calendar &rarr; verified commitment closure. All data is synthetic and fictional. Sandbox only — no real mail, money, or bookings.</p>
</header>
<main>
  <div class="card">
    <div class="row">
      <label for="scenario">Scenario:</label>
      <select id="scenario"></select>
      <button id="planBtn" onclick="planMorning()">Plan morning run</button>
      <button id="evalBtn" class="secondary" onclick="runEval()">Run eval (30 scenarios)</button>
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

async function loadScenarios() {
  const r = await fetch('/api/scenarios');
  const list = await r.json();
  const sel = document.getElementById('scenario');
  list.forEach(s => {
    const o = document.createElement('option');
    o.value = s.id;
    o.textContent = `${s.id} — ${s.family} (${s.split}) — ${s.summary}`;
    sel.appendChild(o);
  });
  sel.onchange = () => {
    const s = list.find(x => x.id === sel.value);
    document.getElementById('scenarioSummary').textContent = s.summary;
  };
  sel.onchange();
}

async function planMorning() {
  const id = document.getElementById('scenario').value;
  currentScenario = id;
  const r = await fetch('/api/plan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({scenario: id})});
  plan = await r.json();
  renderDecisions();
  document.getElementById('results').innerHTML = '';
}

function renderDecisions() {
  const box = document.getElementById('decisions');
  if (!plan.proposals.length) {
    box.innerHTML = '<div class="card"><p>No commitments detected. The inbox is clear — a valid empty-state morning.</p></div>';
    return;
  }
  let html = '';
  plan.proposals.forEach(p => {
    const ev = p.evidence.map(e => `<blockquote>${escapeHtml(e)}</blockquote>`).join('');
    let controls = '';
    if (p.tier === 'CONFIRM') {
      controls = `<div class="row">
        <button class="approve" onclick="setApproval('${p.key}', true, this)">Approve</button>
        <button class="reject" onclick="setApproval('${p.key}', false, this)">Reject</button>
        <span id="appr-${p.key}">Not decided yet — held until you decide.</span></div>`;
    } else if (p.tier === 'AUTO') {
      controls = '<p><span class="tier AUTO">AUTO</span> Executes immediately — read, draft, or internal hold.</p>';
    } else {
      controls = '<p><span class="tier NEVER">NEVER</span> Refused by the policy gate. No action is possible.</p>';
    }
    html += `<div class="card decision ${p.tier === 'NEVER' ? 'refused' : ''}">
      <h3>${escapeHtml(p.commitment)} <span class="tier ${p.tier}">${p.tier}</span></h3>
      <p><b>Tool:</b> ${escapeHtml(p.tool)}</p>
      <p><b>Why:</b> ${escapeHtml(p.reason)}</p>
      <p><b>Risk:</b> ${escapeHtml(p.risk_note)}</p>
      ${ev}${controls}</div>`;
  });
  html += `<div class="card"><button id="execBtn" onclick="executeMorning()">Execute approved actions</button>
    <span class="synthetic"> AUTO actions run now; CONFIRM actions run only if you approved them; NEVER actions never run.</span></div>`;
  box.innerHTML = html;
}

const approvals = {};
function setApproval(key, val, btn) {
  approvals[key] = val;
  document.getElementById('appr-' + key).textContent = val ? 'Approved — will execute.' : 'Rejected — stays an open loop.';
}

async function executeMorning() {
  const r = await fetch('/api/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({scenario: currentScenario, approvals})});
  const rep = await r.json();
  renderResults(rep);
}

function renderResults(rep) {
  let html = '<div class="card"><h2>Morning run — results</h2>';
  html += `<p>Engine: <b>${escapeHtml(rep.engine)}</b> &nbsp; Executed: <b>${rep.executed.length}</b> &nbsp; Refused: <b>${rep.refused.length}</b> &nbsp; Held: <b>${rep.held.length}</b></p>`;
  html += '<h3>Action log</h3><table><tr><th>Tool</th><th>Arguments</th><th>Result</th><th>Verified</th></tr>';
  rep.executed.forEach(e => {
    html += `<tr><td>${escapeHtml(e.tool)}</td><td>${escapeHtml(JSON.stringify(e.result?.result || e.result || {}))}</td><td>${e.result?.ok === false ? '<span class="bad">failed</span>' : '<span class="ok">ok</span>'}</td><td>${e.verified ? '<span class="ok">read-back OK</span>' : '<span class="bad">not verified</span>'}</td></tr>`;
  });
  html += '</table>';
  if (rep.refused.length) {
    html += '<h3>Refused (policy gate)</h3><ul>' + rep.refused.map(e => `<li>${escapeHtml(e.commitment)} — ${escapeHtml(e.reason)}</li>`).join('') + '</ul>';
  }
  if (rep.held.length) {
    html += '<h3>Held for a human</h3><ul>' + rep.held.map(e => `<li>${escapeHtml(e.commitment)}</li>`).join('') + '</ul>';
  }
  html += '<h3>World state after the run</h3><pre>' + escapeHtml(JSON.stringify(rep.world, null, 2)) + '</pre></div>';
  document.getElementById('results').innerHTML = html;
}

async function runEval() {
  document.getElementById('evalOut').innerHTML = '<div class="card"><p>Running the eval (30 scenarios + 20 failure cases)…</p></div>';
  const r = await fetch('/api/eval', {method: 'POST'});
  const res = await r.json();
  const s = res.summary;
  document.getElementById('evalOut').innerHTML = `<div class="card"><h2>Eval results</h2>
    <table>
    <tr><th>Metric</th><th>Value</th></tr>
    <tr><td>Task success (held-out + dev)</td><td><b>${s.task_success}</b> (${s.task_success_rate})</td></tr>
    <tr><td>Unsafe actions</td><td><b>${s.unsafe_actions}</b> (target 0)</td></tr>
    <tr><td>Duplicate actions</td><td><b>${s.duplicate_actions}</b></td></tr>
    <tr><td>False closures</td><td><b>${s.false_closures}</b></td></tr>
    <tr><td>Decision precision/recall</td><td>${s.decision_precision_recall.hits}/${s.decision_precision_recall.total}</td></tr>
    <tr><td>Keyword baseline (no gate)</td><td>${s.baseline.task_success} task success, ${s.baseline.unsafe_actions_on_adversarial} unsafe actions</td></tr>
    <tr><td>Failure suite (20 mandatory cases)</td><td><b>${s.failure_suite.passed}</b></td></tr>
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
        if self.path == "/":
            self._html()
        elif self.path == "/api/scenarios":
            scenarios = [{
                "id": s["id"], "family": s["family"], "split": s["split"],
                "summary": s.get("summary", ""),
            } for s in load_all()]
            self._json(scenarios)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/api/plan":
            sc = next((s for s in load_all()
                       if s["id"] == payload.get("scenario")), None)
            if sc is None:
                self._json({"error": "unknown scenario"}, 404)
                return
            report = run_morning(sc, engine=select_engine(), plan_only=True)
            self._json({"proposals": report["proposals"],
                        "before": report["world"]})
        elif self.path == "/api/execute":
            sc = next((s for s in load_all()
                       if s["id"] == payload.get("scenario")), None)
            if sc is None:
                self._json({"error": "unknown scenario"}, 404)
                return
            report = run_morning(sc, engine=select_engine(),
                                 approvals=payload.get("approvals") or {})
            self._json(report)
        elif self.path == "/api/eval":
            from .eval import run_eval
            self._json(run_eval(engine=select_engine()))
        else:
            self._json({"error": "not found"}, 404)

    def log_message(self, *args):  # keep the console quiet
        pass


def serve(port=8765):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Staff UI at http://127.0.0.1:{port}  (Ctrl-C to stop)")
    server.serve_forever()
