"""Per-investigation caps: dollars, tokens, tool calls and wall clock.

Reserve-then-reconcile: before a model call the estimate is reserved, afterwards the actual is
charged and the estimate released, so a run can overshoot by at most one in-flight call and a
wrong estimate never accumulates. Money is integer micro-dollars.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .money import fmt


class BudgetExceeded(Exception):
    """A cap was reached. Not an error: the agent reports what it has and stops."""

    def __init__(self, cap: str, detail: str) -> None:
        super().__init__(f"{cap}: {detail}")
        self.cap = cap


@dataclass
class Budget:
    max_micros: int
    max_tokens: int = 400_000
    max_tool_calls: int = 60
    max_wall_s: float = 900
    clock: Callable[[], float] = time.monotonic

    spent_micros: int = 0
    spent_tokens: int = 0
    tool_calls: int = 0
    reserved_micros: int = 0
    reserved_tokens: int = 0
    started: float = field(default=-1.0)

    def __post_init__(self) -> None:
        if self.started < 0:
            self.started = self.clock()

    @property
    def elapsed_s(self) -> float:
        return self.clock() - self.started

    def check(self) -> None:
        if self.spent_micros + self.reserved_micros >= self.max_micros:
            raise BudgetExceeded(
                "usd", f"{fmt(self.spent_micros + self.reserved_micros)} of {fmt(self.max_micros)}"
            )
        if self.spent_tokens + self.reserved_tokens >= self.max_tokens:
            raise BudgetExceeded("tokens", f"{self.spent_tokens:,} of {self.max_tokens:,}")
        if self.tool_calls >= self.max_tool_calls:
            raise BudgetExceeded("tool_calls", f"{self.tool_calls} of {self.max_tool_calls}")
        if self.elapsed_s >= self.max_wall_s:
            raise BudgetExceeded("wall", f"{self.elapsed_s:.0f}s of {self.max_wall_s:.0f}s")

    def reserve(self, micros: int, tokens: int) -> None:
        """Refuse a call whose estimate does not fit in what is left, before it is made."""
        self.check()
        committed = self.spent_micros + self.reserved_micros + micros
        if committed > self.max_micros:
            raise BudgetExceeded(
                "usd", f"next call (~{fmt(micros)}) would pass the {fmt(self.max_micros)} cap"
            )
        self.reserved_micros += micros
        self.reserved_tokens += tokens

    def charge(
        self, micros: int, tokens: int, *, reserved_micros: int, reserved_tokens: int
    ) -> None:
        self.reserved_micros = max(0, self.reserved_micros - reserved_micros)
        self.reserved_tokens = max(0, self.reserved_tokens - reserved_tokens)
        self.spent_micros += micros
        self.spent_tokens += tokens

    def count_tool_call(self) -> None:
        self.check()
        self.tool_calls += 1

    def snapshot(self) -> dict[str, int | float | str]:
        return {
            "usd": fmt(self.spent_micros),
            "usd_cap": fmt(self.max_micros),
            "tokens": self.spent_tokens,
            "tool_calls": self.tool_calls,
            "wall_s": round(self.elapsed_s, 1),
        }
