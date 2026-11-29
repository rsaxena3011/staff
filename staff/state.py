"""Staff — durable state (C106 Homingo Hack Days, A3).

Every run persists to SQLite (stdlib sqlite3): one row per obligation with a
stable ID, its evidence, its owner, its status, and the idempotency key of
the action that closed it. A second-day reply finds the same obligation by
its stable ID and carries it forward instead of dropping it or duplicating
it.
"""

from __future__ import annotations

import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (
    id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    commitment TEXT NOT NULL,
    status TEXT NOT NULL,           -- open | waiting_human | closed | refused
    owner TEXT NOT NULL,            -- persona email, or 'human' when waiting
    evidence TEXT NOT NULL,         -- JSON list of quoted thread lines
    action_id TEXT,                 -- stable ID of the closing action
    idem_key TEXT,                  -- idempotency key of the closing action
    updated_day TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    engine TEXT NOT NULL,
    started_at TEXT NOT NULL,
    result TEXT NOT NULL            -- JSON summary
);
"""


class State:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def upsert_obligation(self, obligation: dict):
        self.conn.execute(
            """INSERT INTO obligations
               (id, scenario_id, thread_id, commitment, status, owner,
                evidence, action_id, idem_key, updated_day)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status, owner=excluded.owner,
                 evidence=excluded.evidence, action_id=excluded.action_id,
                 idem_key=excluded.idem_key,
                 updated_day=excluded.updated_day""",
            (obligation["id"], obligation["scenario_id"],
             obligation["thread_id"], obligation["commitment"],
             obligation["status"], obligation["owner"],
             json.dumps(obligation.get("evidence", [])),
             obligation.get("action_id"), obligation.get("idem_key"),
             obligation["updated_day"]))
        self.conn.commit()

    def get_obligation(self, obligation_id: str):
        row = self.conn.execute(
            "SELECT * FROM obligations WHERE id = ?", (obligation_id,)
        ).fetchone()
        if not row:
            return None
        cols = [c[0] for c in self.conn.execute(
            "SELECT * FROM obligations LIMIT 0").description]
        d = dict(zip(cols, row))
        d["evidence"] = json.loads(d["evidence"])
        return d

    def open_obligations(self, scenario_id: str):
        rows = self.conn.execute(
            "SELECT * FROM obligations WHERE scenario_id = ? "
            "AND status IN ('open', 'waiting_human')",
            (scenario_id,)).fetchall()
        cols = [c[0] for c in self.conn.execute(
            "SELECT * FROM obligations LIMIT 0").description]
        out = []
        for row in rows:
            d = dict(zip(cols, row))
            d["evidence"] = json.loads(d["evidence"])
            out.append(d)
        return out

    def record_run(self, run_id, scenario_id, engine, started_at, result):
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (run_id, scenario_id, engine, "
            "started_at, result) VALUES (?, ?, ?, ?, ?)",
            (run_id, scenario_id, engine, started_at, json.dumps(result)))
        self.conn.commit()

    def close(self):
        self.conn.close()
