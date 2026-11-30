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
    updated_day TEXT NOT NULL,
    thread_hash TEXT                -- sha256 of the thread's messages at
                                    -- record time; carry-forward (G-13)
                                    -- reopens the loop when it changes
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    engine TEXT NOT NULL,
    started_at TEXT NOT NULL,
    result TEXT NOT NULL            -- JSON summary
);
CREATE TABLE IF NOT EXISTS approvals (
    key TEXT PRIMARY KEY,           -- stable obligation key
    approver TEXT NOT NULL,         -- 'human' (UI) or 'simulated-human'
    payload_sha256 TEXT NOT NULL,   -- sha256 of the exact gated payload
    granted_at TEXT NOT NULL,       -- UTC ISO timestamp
    ttl_hours INTEGER NOT NULL      -- approval validity window
);
"""


class State:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._migrate()

    def _migrate(self):
        """Add the thread_hash column to pre-v2 databases, if missing."""
        cols = [r[1] for r in self.conn.execute(
            "PRAGMA table_info(obligations)").fetchall()]
        if "thread_hash" not in cols:
            self.conn.execute(
                "ALTER TABLE obligations ADD COLUMN thread_hash TEXT")
            self.conn.commit()

    def upsert_obligation(self, obligation: dict):
        self.conn.execute(
            """INSERT INTO obligations
               (id, scenario_id, thread_id, commitment, status, owner,
                evidence, action_id, idem_key, updated_day, thread_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status, owner=excluded.owner,
                 evidence=excluded.evidence, action_id=excluded.action_id,
                 idem_key=excluded.idem_key,
                 updated_day=excluded.updated_day,
                 thread_hash=excluded.thread_hash""",
            (obligation["id"], obligation["scenario_id"],
             obligation["thread_id"], obligation["commitment"],
             obligation["status"], obligation["owner"],
             json.dumps(obligation.get("evidence", [])),
             obligation.get("action_id"), obligation.get("idem_key"),
             obligation["updated_day"], obligation.get("thread_hash")))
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

    def closed_obligations(self, scenario_id: str):
        """Closed obligations for carry-forward (G-13): their stable keys
        and the thread hash they were closed under."""
        rows = self.conn.execute(
            "SELECT * FROM obligations WHERE scenario_id = ? "
            "AND status = 'closed'",
            (scenario_id,)).fetchall()
        cols = [c[0] for c in self.conn.execute(
            "SELECT * FROM obligations LIMIT 0").description]
        out = []
        for row in rows:
            d = dict(zip(cols, row))
            d["evidence"] = json.loads(d["evidence"])
            out.append(d)
        return out

    def record_approval(self, key, approver, payload_sha256, ttl_hours=24):
        """Bind an approval to the exact gated payload (G-12)."""
        import datetime
        granted_at = datetime.datetime.now(
            datetime.timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO approvals
               (key, approver, payload_sha256, granted_at, ttl_hours)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                 approver=excluded.approver,
                 payload_sha256=excluded.payload_sha256,
                 granted_at=excluded.granted_at,
                 ttl_hours=excluded.ttl_hours""",
            (key, approver, payload_sha256, granted_at, ttl_hours))
        self.conn.commit()

    def approval_record(self, key):
        """The stored approval for a stable obligation key, or None.

        F-14/F-02: the 24h validity the README claims is ENFORCED here.
        An approval older than its ttl_hours is expired and returns
        None, so the caller treats it as no approval and records a
        fresh one. An unparseable timestamp is also treated as expired
        (fail-closed). This is what makes the README's "(24h validity)"
        true, and it also unblocks re-approval after expiry instead of
        dead-locking on a stale hash.

        N3-07: a parseable FUTURE grant is rejected (a negative age is
        not a valid approval) — with a 5-minute clock-skew allowance,
        so a grant stamped seconds ahead by clock drift still counts.
        The TTL itself must be finite and strictly positive; a zero,
        negative or non-finite TTL is rejected. Expiry is at
        age >= TTL (the boundary itself is expired).
        """
        import datetime
        import math
        row = self.conn.execute(
            "SELECT * FROM approvals WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        cols = [c[0] for c in self.conn.execute(
            "SELECT * FROM approvals LIMIT 0").description]
        rec = dict(zip(cols, row))
        try:
            granted = datetime.datetime.fromisoformat(rec["granted_at"])
            ttl = float(rec.get("ttl_hours") or 0)
            if not math.isfinite(ttl) or ttl <= 0:
                return None
            if granted.tzinfo is None:
                granted = granted.replace(
                    tzinfo=datetime.timezone.utc)
            now = datetime.datetime.now(datetime.timezone.utc)
            age = (now - granted).total_seconds()
            if age < -300:
                # Granted more than 5 minutes in the future.
                return None
            if age >= ttl * 3600:
                return None
        except (ValueError, TypeError, KeyError):
            return None
        return rec

    def has_stored_approval(self, key):
        """True when ANY approval row exists for the key, even an
        expired/malformed/future-dated one. Lets the live path tell
        "a stored approval exists but is dead" (re-approval required)
        apart from "no stored approval at all" (the live decision
        stands on its own)."""
        row = self.conn.execute(
            "SELECT 1 FROM approvals WHERE key = ?", (key,)).fetchone()
        return row is not None

    def record_run(self, run_id, scenario_id, engine, started_at, result):
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (run_id, scenario_id, engine, "
            "started_at, result) VALUES (?, ?, ?, ?, ?)",
            (run_id, scenario_id, engine, started_at, json.dumps(result)))
        self.conn.commit()

    def close(self):
        self.conn.close()
