"""The evidence ledger. Every tool result gets an id (E1, E2, ...); every claim cites ids.

This is the PLE lesson made structural: a diagnosis that cites nothing, or cites an id that was
never observed, is rejected before it reaches anyone (invariant 4).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Entry:
    id: str
    tool: str
    query: str
    result: str
    error: bool = False


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)

    def record(self, tool: str, query: str, result: str, *, error: bool = False) -> Entry:
        entry = Entry(f"E{len(self.entries) + 1}", tool, query, result, error)
        self.entries[entry.id] = entry
        return entry

    def unknown(self, ids: list[str] | tuple[str, ...]) -> list[str]:
        return [i for i in ids if i not in self.entries]

    def cited(self, ids: list[str] | tuple[str, ...]) -> list[Entry]:
        return [self.entries[i] for i in ids if i in self.entries]
