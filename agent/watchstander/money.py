"""Money as integer micro-dollars (1 USD = 1_000_000). Never a float (invariant 6)."""

from __future__ import annotations

from dataclasses import dataclass

MICROS_PER_USD = 1_000_000


def usd(text: str) -> int:
    """Parse a decimal dollar string ("0.20", "4") into micro-dollars, exactly."""
    whole, _, frac = text.strip().partition(".")
    if len(frac) > 6:
        raise ValueError(f"{text!r} has more precision than a micro-dollar")
    return int(whole or "0") * MICROS_PER_USD + int((frac or "0").ljust(6, "0"))


def fmt(micros: int) -> str:
    sign = "-" if micros < 0 else ""
    m = abs(micros)
    return f"{sign}${m // MICROS_PER_USD}.{m % MICROS_PER_USD:06d}"


@dataclass(frozen=True)
class Price:
    """Micro-dollars per million tokens."""

    input: int
    output: int
    cache_read: int
    cache_write: int

    @classmethod
    def of(cls, input_usd: str, output_usd: str, cache_read_usd: str | None = None) -> Price:
        i = usd(input_usd)
        return cls(
            input=i,
            output=usd(output_usd),
            cache_read=usd(cache_read_usd) if cache_read_usd else i // 10,
            cache_write=i * 5 // 4,  # 5-minute cache writes bill at 1.25x input
        )

    def cost(
        self, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0
    ) -> int:
        total = (
            input_tokens * self.input
            + output_tokens * self.output
            + cache_read * self.cache_read
            + cache_write * self.cache_write
        )
        return -(-total // 1_000_000)  # round up: never under-report spend


FREE = Price(0, 0, 0, 0)

#: First-party list prices (USD per MTok) as of 2026-11. Unknown models price as free only when
#: they are local; the router refuses an unpriced cloud model rather than guessing.
PRICES: dict[str, Price] = {
    "claude-opus-5-5": Price.of("4", "20", "0.20"),
    "claude-sonnet-5-5": Price.of("2", "10", "0.10"),
    "claude-haiku-5-5": Price.of("0.10", "0.50"),
    "claude-opus-4-8": Price.of("5", "25"),
    "claude-sonnet-5": Price.of("2", "10"),
    "gemini-2.5-pro": Price.of("1.25", "10", "0.3125"),
    "gemini-2.5-flash": Price.of("0.30", "2.50", "0.075"),
    "gemini-3.8-flash": Price.of("0.30", "2.50", "0.075"),
    "gemini-4-argon": Price.of("0.50", "3.00", "0.125"),
}

#: Model-id prefixes served on a flat-rate subscription (OpenCode Go). A call there costs no
#: marginal money, so they price at zero; the spend cap does not bind on them, the token, tool
#: call and wall-clock caps still do. Usage counts against the plan's own limits.
SUBSCRIPTION_PREFIXES: tuple[str, ...] = ("opencode-go/",)


def is_subscription(model: str) -> bool:
    return model.startswith(SUBSCRIPTION_PREFIXES)
