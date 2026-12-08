"""SQLite persistence for incidents, approvals, and cross-incident action history.

Keeps pending approvals, incident timelines, and per-target cooldowns across pod restarts using
only Python's standard library `sqlite3`.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import Incident, PendingApproval
    from .rules import PastAction

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    alert TEXT NOT NULL,
    labels_json TEXT NOT NULL,
    status TEXT NOT NULL,
    diagnosis_json TEXT,
    proposals_json TEXT NOT NULL,
    error TEXT,
    events_json TEXT NOT NULL,
    cost_micros INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    proposal_json TEXT NOT NULL,
    answered INTEGER NOT NULL,
    approved INTEGER NOT NULL,
    approved_by TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS action_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    incident TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT,
    namespace TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL,
    executed INTEGER NOT NULL
);
"""


class StateStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(action_history)").fetchall()
            }
            if "namespace" not in cols:
                self._conn.execute(
                    "ALTER TABLE action_history ADD COLUMN namespace TEXT NOT NULL DEFAULT ''"
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save_incident(self, inc: Incident) -> None:
        r = inc.result
        diag = r.diagnosis.__dict__ if r and r.diagnosis else None
        proposals = [dict(p.__dict__) for p in list(r.proposals)] if r else []
        events_copy = list(inc.events.events)
        cost = r.cost_micros if r else 0
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO incidents
                    (id, alert, labels_json, status, diagnosis_json, proposals_json, error,
                     events_json, cost_micros, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    diagnosis_json=excluded.diagnosis_json,
                    proposals_json=excluded.proposals_json,
                    error=excluded.error,
                    events_json=excluded.events_json,
                    cost_micros=excluded.cost_micros,
                    updated_at=excluded.updated_at
                """,
                (
                    inc.id,
                    inc.alert,
                    json.dumps(dict(inc.labels)),
                    inc.status,
                    json.dumps(diag, default=list) if diag is not None else None,
                    json.dumps(proposals, default=list),
                    inc.error,
                    json.dumps(events_copy, default=str),
                    cost,
                    time.time(),
                ),
            )
            self._conn.commit()

    def load_incidents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM incidents ORDER BY updated_at ASC").fetchall()
        out = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    "alert": row["alert"],
                    "labels": json.loads(row["labels_json"]),
                    "status": row["status"],
                    "diagnosis": json.loads(row["diagnosis_json"])
                    if row["diagnosis_json"]
                    else None,
                    "proposals": json.loads(row["proposals_json"]),
                    "error": row["error"],
                    "events": json.loads(row["events_json"]),
                    "cost_micros": row["cost_micros"],
                }
            )
        return out

    def save_approval(self, pending: PendingApproval) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO approvals
                    (id, incident_id, proposal_json, answered, approved, approved_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    proposal_json=excluded.proposal_json,
                    answered=excluded.answered,
                    approved=excluded.approved,
                    approved_by=excluded.approved_by,
                    updated_at=excluded.updated_at
                """,
                (
                    pending.id,
                    pending.incident_id,
                    json.dumps(pending.proposal.__dict__, default=list),
                    int(pending.done.is_set()),
                    int(pending.approved),
                    pending.approved_by,
                    time.time(),
                ),
            )
            self._conn.commit()

    def load_approvals(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM approvals ORDER BY updated_at ASC").fetchall()
        return [
            {
                "id": row["id"],
                "incident_id": row["incident_id"],
                "proposal": json.loads(row["proposal_json"]),
                "answered": bool(row["answered"]),
                "approved": bool(row["approved"]),
                "approved_by": row["approved_by"],
            }
            for row in rows
        ]

    def record_action(self, action: PastAction) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO action_history (incident, kind, target, namespace, at, executed) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    action.incident,
                    action.kind,
                    action.target,
                    action.namespace,
                    action.at,
                    int(action.executed),
                ),
            )
            self._conn.commit()

    def load_history(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT incident, kind, target, namespace, at, executed "
                "FROM action_history ORDER BY seq ASC"
            ).fetchall()
        return [
            {
                "incident": row["incident"],
                "kind": row["kind"],
                "target": row["target"],
                "namespace": row["namespace"],
                "at": float(row["at"]),
                "executed": bool(row["executed"]),
            }
            for row in rows
        ]
