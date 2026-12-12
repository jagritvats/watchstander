"""The evidence ledger. Every tool result gets an id (E1, E2, ...); every claim cites ids.

This is the PLE lesson made structural: a diagnosis that cites nothing, or cites an id that was
never observed, is rejected before it reaches anyone (invariant 4). So is one that cites only
failed queries and empty results nobody showed to be real: an empty answer from a source that
stopped collecting looks exactly like a healthy system.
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
    #: An empty result whose source could not be shown to be collecting (a target down, a
    #: dropped scrape, logs no longer arriving). It looks like "nothing wrong" and proves nothing.
    unverified: bool = False

    @property
    def proves_nothing(self) -> bool:
        """A failed query or an unverified empty result: no claim can rest on it alone."""
        return self.error or self.unverified


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)

    def record(
        self, tool: str, query: str, result: str, *, error: bool = False, unverified: bool = False
    ) -> Entry:
        entry = Entry(f"E{len(self.entries) + 1}", tool, query, result, error, unverified)
        self.entries[entry.id] = entry
        return entry

    def unknown(self, ids: list[str] | tuple[str, ...]) -> list[str]:
        return [i for i in ids if i not in self.entries]

    def cited(self, ids: list[str] | tuple[str, ...]) -> list[Entry]:
        return [self.entries[i] for i in ids if i in self.entries]

    def only_weak(self, ids: list[str] | tuple[str, ...]) -> list[Entry]:
        """The cited entries if every one of them proves nothing (errors, unverified empties);
        an empty list if any of them is a real observation."""
        cited = self.cited(ids)
        return cited if cited and all(e.proves_nothing for e in cited) else []
