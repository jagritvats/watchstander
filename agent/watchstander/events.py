"""Append-only incident event log: the timeline, the audit trail, and what replay compares.

One JSON object per line, numbered. The vocabulary is fixed so a report or a UI never has to
guess what an event means.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Literal

Kind = Literal[
    "incident.opened",
    "model.turn",
    "tool.called",
    "tool.failed",
    "diagnosis.drafted",
    "action.proposed",
    "action.decided",
    "action.executed",
    "action.failed",
    "recovery.checked",
    "recovery.snapshot_failed",
    "action.rolled_back",
    "action.left_in_place",
    "action.rollback_failed",
    "action.rollback_skipped",
    "budget.exhausted",
    "incident.closed",
]


class EventLog:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.events: list[dict[str, Any]] = []
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    def emit(self, kind: Kind, /, **data: Any) -> dict[str, Any]:
        event = {"seq": len(self.events) + 1, "ts": round(time.time(), 3), "kind": kind, **data}
        self.events.append(event)
        if self.path is not None:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, default=str) + "\n")
        return event

    def of_kind(self, kind: Kind) -> list[dict[str, Any]]:
        return [e for e in self.events if e["kind"] == kind]
