"""Provider-neutral chat interface.

The loop keeps a neutral transcript; each provider translates it. Assistant entries keep the
provider's own content (`raw`) so it can be sent back unchanged: Claude's thinking blocks must
round-trip exactly, and replay needs the same bytes to hit the same cache key.

Transcript entries:
    {"role": "user", "content": str}
    {"role": "assistant", "text": str, "tool_calls": [ToolCall...], "raw": Any}
    {"role": "tool", "results": [{"id": str, "content": str, "is_error": bool}]}
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

from ..money import FREE, PRICES, Price, is_subscription

Stop = Literal["end", "tool", "max_tokens", "refusal", "error"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read + self.cache_write


@dataclass(frozen=True)
class Turn:
    text: str
    tool_calls: tuple[ToolCall, ...]
    stop: Stop
    usage: Usage
    #: The model that actually served the turn (a fallback can differ from the one asked for).
    model: str
    raw: Any = None
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["tool_calls"] = [asdict(c) for c in self.tool_calls]
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Turn:
        return cls(
            text=d["text"],
            tool_calls=tuple(ToolCall(**c) for c in d["tool_calls"]),
            stop=d["stop"],
            usage=Usage(**d["usage"]),
            model=d["model"],
            raw=d.get("raw"),
            detail=d.get("detail", ""),
        )

    def as_entry(self) -> dict[str, Any]:
        return {
            "role": "assistant",
            "text": self.text,
            "tool_calls": list(self.tool_calls),
            "raw": self.raw,
        }


class ChatModel(Protocol):
    name: str
    local: bool

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn: ...


def price_for(model: str, *, local: bool) -> Price:
    if local or is_subscription(model):
        return FREE
    try:
        return PRICES[model]
    except KeyError:
        raise ValueError(
            f"no price known for cloud model {model!r}; add it to watchstander.money.PRICES"
        ) from None


@dataclass
class ScriptedModel:
    """Plays back prepared turns. For tests and for the deterministic demo."""

    turns: list[Turn]
    name: str = "scripted"
    local: bool = True
    seen: list[list[dict[str, Any]]] = field(default_factory=list)

    def complete(
        self, system: str, transcript: list[dict[str, Any]], tools: list[ToolSpec], max_tokens: int
    ) -> Turn:
        self.seen.append(list(transcript))
        if not self.turns:
            return Turn("", (), "end", Usage(), self.name)
        return self.turns.pop(0)
