"""Tool plumbing: every call is checked, executed, and written to the evidence ledger.

The model sees each result prefixed with its evidence id, `[E7] ...`, which is what it cites.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..ledger import Ledger
from ..llm.base import ToolCall, ToolSpec

MAX_RESULT_CHARS = 6000

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list}


class ToolInputError(ValueError):
    pass


class Observation(str):
    """A tool result that carries a note for the ledger. It is a plain string to every caller.

    unverified: the result is empty and the tool could not show that its source was collecting
    (a scrape target gone, logs no longer arriving), so the empty answer proves nothing.
    """

    unverified: bool

    def __new__(cls, text: str, *, unverified: bool = False) -> Observation:
        obj = super().__new__(cls, text)
        obj.unverified = unverified
        return obj


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: dict[str, dict[str, Any]]
    required: tuple[str, ...]
    fn: Callable[..., str]
    #: Control tools (diagnosis, proposals) are not observations and get no evidence id.
    evidence: bool = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            self.name,
            self.description,
            {
                "type": "object",
                "properties": self.params,
                "required": list(self.required),
                "additionalProperties": False,
            },
        )

    def validate(self, args: dict[str, Any]) -> dict[str, Any]:
        missing = [r for r in self.required if args.get(r) in (None, "")]
        if missing:
            raise ToolInputError(f"missing required argument(s): {', '.join(missing)}")
        extra = set(args) - set(self.params)
        if extra:
            raise ToolInputError(f"unknown argument(s): {', '.join(sorted(extra))}")
        clean: dict[str, Any] = {}
        for k, v in args.items():
            if v is None:
                continue
            want = _TYPES.get(self.params[k].get("type", "string"), object)
            if want is int and isinstance(v, str) and v.strip().lstrip("-").isdigit():
                v = int(v)  # some models quote numbers
            if not isinstance(v, want) or (want is int and isinstance(v, bool)):
                raise ToolInputError(f"argument {k!r} should be {self.params[k].get('type')}")
            enum = self.params[k].get("enum")
            if enum and v not in enum:
                raise ToolInputError(f"argument {k!r} must be one of {enum}")
            clean[k] = v
        return clean


def clip(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} more characters cut; narrow the query]"


@dataclass
class Outcome:
    content: str
    is_error: bool
    evidence_id: str | None


class ToolBox:
    def __init__(self, tools: list[Tool], ledger: Ledger) -> None:
        names = [t.name for t in tools]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate tool names in {names}")
        self.tools = {t.name: t for t in tools}
        self.ledger = ledger

    @property
    def specs(self) -> list[ToolSpec]:
        return [t.spec for t in self.tools.values()]

    def call(self, call: ToolCall) -> Outcome:
        tool = self.tools.get(call.name)
        if tool is None:
            return Outcome(f"no tool named {call.name!r}", True, None)
        unverified = False
        try:
            args = tool.validate(call.input)
            raw = tool.fn(**args)
            unverified = bool(getattr(raw, "unverified", False))
            result, failed = clip(raw), False
        except ToolInputError as e:
            return Outcome(f"bad input: {e}", True, None)
        except Exception as e:  # a failed query is itself an observation
            result, failed = f"{type(e).__name__}: {e}", True
        if not tool.evidence:
            return Outcome(result, failed, None)
        query = ", ".join(f"{k}={v!r}" for k, v in sorted(args.items()))
        entry = self.ledger.record(tool.name, query, result, error=failed, unverified=unverified)
        return Outcome(f"[{entry.id}] {result}", failed, entry.id)
