"""Runbooks and past incidents: what the team wrote down before. Useful, and sometimes stale.

Every document carries when it was written and what it applies to, and the tools always show
both, so an agent can notice that a past incident predates a change. Search is plain keyword
scoring (BM25); the corpus is small and the point is the metadata, not the retrieval.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

from .base import Tool

_WORD = re.compile(r"[a-z0-9][a-z0-9_.-]*")


@dataclass(frozen=True)
class Doc:
    id: str
    kind: str  # "runbook" | "incident"
    title: str
    date: str
    applies_to: str
    body: str

    def render(self) -> str:
        return (
            f"[{self.id}] {self.title}\n"
            f"written: {self.date} | applies to: {self.applies_to or 'unspecified'}\n"
            f"{self.body.strip()}"
        )


def parse(path: Path) -> Doc:
    text = path.read_text(encoding="utf-8")
    meta: dict = {}
    if text.startswith("---"):
        _, front, text = text.split("---", 2)
        meta = yaml.safe_load(front) or {}
    return Doc(
        id=str(meta.get("id", path.stem)),
        kind=str(meta.get("kind", "runbook")),
        title=str(meta.get("title", path.stem)),
        date=str(meta.get("date", "")),
        applies_to=str(meta.get("applies_to", "")),
        body=text,
    )


_PART = re.compile(r"[-_.]")


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _tokens(text: str) -> list[str]:
    """Compound names whole (orders.placed-dlt) and their parts (orders, placed, dlt), stemmed."""
    out = []
    for word in _WORD.findall(text.lower()):
        out.append(word)
        parts = [w for w in _PART.split(word) if w]
        if len(parts) > 1:
            out.extend(_stem(w) for w in parts)
        else:
            stemmed = _stem(word)
            if stemmed != word:
                out.append(stemmed)
    return out


class Knowledge:
    def __init__(self, docs: list[Doc]) -> None:
        self.docs = docs
        self._tf = [Counter(_tokens(f"{d.title} {d.body}")) for d in docs]
        self._len = [sum(tf.values()) for tf in self._tf]
        self._avg = (sum(self._len) / len(self._len)) if docs else 1.0
        df: Counter[str] = Counter()
        for tf in self._tf:
            df.update(tf.keys())
        n = len(docs)
        self._idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}

    @classmethod
    def load(cls, *dirs: Path | str) -> Knowledge:
        docs = []
        for d in dirs:
            p = Path(d)
            if p.is_dir():
                docs.extend(parse(f) for f in sorted(p.rglob("*.md")))
        return cls(docs)

    def search(self, query: str, kind: str, k: int = 3) -> str:
        q = _tokens(query)
        scored = []
        for i, d in enumerate(self.docs):
            if d.kind != kind:
                continue
            tf, length = self._tf[i], self._len[i]
            s = 0.0
            for w in q:
                f = tf.get(w, 0)
                if f:
                    s += self._idf[w] * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * length / self._avg))
            if s > 0:
                scored.append((s, d))
        if not scored:
            return f"no {kind}s match {query!r}"
        scored.sort(key=lambda x: -x[0])
        return "\n\n".join(d.render() for _, d in scored[:k])

    def tools(self) -> list[Tool]:
        q = {"query": {"type": "string"}}
        return [
            Tool(
                "search_runbooks",
                "Search the team's runbooks. Each shows when it was written and what it applies "
                "to; check that against what you observe.",
                q,
                ("query",),
                lambda query: self.search(query, "runbook"),
            ),
            Tool(
                "past_incidents",
                "Search write-ups of past incidents: symptom, cause, fix, date, and the build or "
                "configuration they happened on. The system changes; a past cause is a lead, "
                "not a conclusion.",
                q,
                ("query",),
                lambda query: self.search(query, "incident"),
            ),
        ]
