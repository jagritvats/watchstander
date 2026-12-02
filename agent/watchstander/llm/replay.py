"""Record and replay model turns, keyed by a hash of the exact request.

CI runs the bench in `replay` mode: every turn comes from the cache and a miss is an error, so
CI never spends (invariant 5). Live runs use `record`, which calls the model and stores each turn.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Literal

from .base import ChatModel, ToolSpec, Turn

Mode = Literal["record", "replay", "auto"]


class ReplayMiss(LookupError):
    pass


def _plain(o: Any) -> Any:
    if is_dataclass(o) and not isinstance(o, type):
        return asdict(o)
    raise TypeError(f"cannot hash {type(o).__name__}")


def request_key(
    model: str,
    system: str,
    transcript: list[dict[str, Any]],
    tools: list[ToolSpec],
    max_tokens: int,
) -> str:
    payload = {
        "model": model,
        "system": system,
        "transcript": transcript,
        "tools": tools,
        "max_tokens": max_tokens,
    }
    blob = json.dumps(payload, sort_keys=True, default=_plain, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


class TurnCache:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute(
            "create table if not exists turns (key text primary key, model text, turn text)"
        )

    def get(self, key: str) -> Turn | None:
        with self._lock:
            row = self._db.execute("select turn from turns where key = ?", (key,)).fetchone()
        return Turn.from_json(json.loads(row[0])) if row else None

    def put(self, key: str, model: str, turn: Turn) -> None:
        with self._lock:
            self._db.execute(
                "insert or replace into turns values (?, ?, ?)",
                (key, model, json.dumps(turn.to_json())),
            )


class ReplayModel:
    """Wraps a model. `replay` never calls it; `record` always does; `auto` calls on a miss."""

    def __init__(
        self, inner: ChatModel | None, cache: TurnCache, mode: Mode, name: str | None = None
    ):
        if inner is None and mode != "replay":
            raise ValueError("only replay mode can run without a model")
        self.inner = inner
        self.cache = cache
        self.mode = mode
        self.name = name or (inner.name if inner else "replay")
        #: A replayed turn costs nothing, whatever the recorded model was.
        self.local = mode == "replay" or bool(inner and inner.local)
        self.hits = 0
        self.misses = 0

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn:
        key = request_key(self.name, system, transcript, tools, max_tokens)
        if self.mode != "record":
            cached = self.cache.get(key)
            if cached is not None:
                self.hits += 1
                return cached
            if self.mode == "replay":
                raise ReplayMiss(f"no recorded turn for request {key[:12]}")
        self.misses += 1
        assert self.inner is not None
        turn = self.inner.complete(system, transcript, tools, max_tokens)
        self.cache.put(key, self.name, turn)
        return turn
