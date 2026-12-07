"""Which actions the agent may take. The model proposes; this decides (invariant 3).

Deterministic and table-driven, so it can be read in a minute and tested exhaustively.

Tiers:
    1  reversible and scoped: restart or roll back one deployment, replay one dead-letter topic
    2  reversible but wide: scale a deployment, change a setting
    3  irreversible: delete or purge data. Never allowed, approved or not.

Modes:
    read-only   nothing executes (agent v1, and any run without an approver)
    approve-all every tier 1-2 action waits for a human
    auto-tier1  tier 1 runs without asking; tier 2 waits for a human

Any other mode string is a configuration error and denies everything.

A kind the attached executor cannot perform is denied too, so nobody is asked to approve an
action that would only fail (`executable`; None means the caller did not say, as in the bench).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Mode = Literal["read-only", "approve-all", "auto-tier1"]
MODES: tuple[str, ...] = ("read-only", "approve-all", "auto-tier1")
Decision = Literal["allow", "needs-approval", "deny"]

#: kind -> tier. Anything not listed is unknown and denied.
CATALOG: dict[str, int] = {
    "rollout-restart": 1,
    "rollback-deployment": 1,
    "replay-dlq": 1,
    "scale-deployment": 2,
    "set-config": 2,
    "purge-topic": 3,
    "delete-topic": 3,
    "delete-pvc": 3,
    "delete-pod-data": 3,
}

#: What the agent may act on at all. Infrastructure it does not own is out of reach.
TARGETS = frozenset(
    {
        "ledger-service",
        "settlement-worker",
        "pricing-api",
        "redis-proxy",
        "postgres-proxy",
        "loadgen",
        "loadgen-spike",
    }
)


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    tier: int
    reason: str


def decide(
    kind: str, target: str | None, mode: Mode, executable: frozenset[str] | None = None
) -> Verdict:
    tier = CATALOG.get(kind)
    if tier is None:
        return Verdict("deny", 0, f"{kind!r} is not in the action catalog")
    if tier >= 3:
        return Verdict("deny", tier, f"{kind} is irreversible; only a human does that, by hand")
    if target not in TARGETS:
        return Verdict("deny", tier, f"target {target!r} is not something the agent may change")
    if mode not in MODES:
        return Verdict("deny", tier, f"unknown mode {mode!r}: nothing executes")
    if mode == "read-only":
        return Verdict("deny", tier, "read-only mode: recorded as a recommendation, not executed")
    if executable is not None and kind not in executable:
        return Verdict("deny", tier, f"no executor for {kind} here: recorded as a recommendation")
    if mode == "auto-tier1" and tier == 1:
        return Verdict("allow", tier, "tier 1 (reversible, scoped) runs without approval")
    return Verdict("needs-approval", tier, f"tier {tier} needs a human approval in {mode} mode")
