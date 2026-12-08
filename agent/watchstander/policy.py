"""Which actions the agent may take. The model proposes; this decides (invariant 3).

Deterministic and table-driven, so it can be read in a minute and tested exhaustively.

Tiers:
    0  no cluster change: escalate to a human with a recommended step. Always allowed.
    1  reversible and scoped: restart Deployment/StatefulSet, roll back Deployment, delete one pod
    2  reversible but wide: scale, resources/HPA, one ConfigMap key, replay DLQ, pause traffic
    3  irreversible: delete or purge data. Never allowed, approved or not.

Modes:
    read-only   nothing executes (agent v1, and any run without an approver)
    approve-all every tier 1-2 action waits for a human
    auto-tier1  tier 1 runs without asking; tier 2 waits for a human

Any other mode string is a configuration error and denies everything.

A kind the attached executor cannot perform is denied too, so nobody is asked to approve an
action that would only fail (`executable`; None means the caller did not say, as in the bench).

Scope (`watchstander.scope`): which targets exist, which kinds are on, per-target kinds and a
per-target mode come from a validated file. The scope can only narrow this module's ceilings:
an effective tier is max(built-in, configured), tier 3 is denied before the scope is consulted,
and a target mode can only be stricter. Without a scope, `DEFAULT_SCOPE` gives the rules below
exactly. Further restrictions (limits, cooldowns, freezes, your own rules) are layered on top in
`watchstander.rules`; they can turn an allow into needs-approval or deny, never the reverse.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from watchstander.scope import Scope

Mode = Literal["read-only", "approve-all", "auto-tier1"]
MODES: tuple[str, ...] = ("read-only", "approve-all", "auto-tier1")
Decision = Literal["allow", "needs-approval", "deny"]

#: kind -> tier. Anything not listed is unknown and denied.
CATALOG: dict[str, int] = {
    "escalate": 0,
    "rollout-restart": 1,
    "rollback-deployment": 1,
    "delete-pod": 1,
    "scale-deployment": 2,
    "set-resources": 2,
    "set-config": 2,
    "replay-dlq": 2,
    "pause-traffic": 2,
    "hpa-bounds": 2,
    "purge-topic": 3,
    "delete-topic": 3,
    "delete-pvc": 3,
    "delete-pod-data": 3,
}

#: Kinds that change workload/config specs (may conflict with GitOps self-heal like ArgoCD/Flux).
SPEC_MUTATING = frozenset(
    {
        "rollback-deployment",
        "scale-deployment",
        "pause-traffic",
        "set-resources",
        "set-config",
        "hpa-bounds",
    }
)

#: The default scope's targets (the shop demo). A scope file replaces this list.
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
    kind: str,
    target: str | None,
    mode: Mode,
    executable: frozenset[str] | None = None,
    scope: Scope | None = None,
    *,
    namespace: str | None = None,
    labels: Mapping[str, str] | None = None,
) -> Verdict:
    if scope is None:
        from watchstander.scope import DEFAULT_SCOPE as scope
    from watchstander.scope import narrower

    base = CATALOG.get(kind)
    if base is None:
        return Verdict("deny", 0, f"{kind!r} is not in the action catalog")
    if base == 0:
        if mode not in MODES:
            return Verdict("deny", 0, f"unknown mode {mode!r}: nothing executes")
        return Verdict("allow", 0, f"{kind} makes no cluster change; always allowed")
    tier = max(base, scope.tier_of(kind))  # a scope may raise a tier, never lower it
    if tier >= 3:
        return Verdict("deny", tier, f"{kind} is irreversible; only a human does that, by hand")
    if not scope.enabled(kind):
        return Verdict("deny", tier, f"{kind} is switched off in this scope")
    t = scope.target(target, namespace=namespace, labels=labels)
    if t is None:
        return Verdict("deny", tier, f"target {target!r} is not something the agent may change")
    if not t.allows(kind):
        return Verdict("deny", tier, f"{kind} is not allowed on {target} in this scope")
    mode = narrower(mode, t.mode)  # type: ignore[assignment]
    if mode not in MODES:
        return Verdict("deny", tier, f"unknown mode {mode!r}: nothing executes")
    if mode == "read-only":
        return Verdict("deny", tier, "read-only mode: recorded as a recommendation, not executed")
    if executable is not None and kind not in executable:
        return Verdict("deny", tier, f"no executor for {kind} here: recorded as a recommendation")
    if mode == "auto-tier1" and tier == 1:
        return Verdict("allow", tier, "tier 1 (reversible, scoped) runs without approval")
    return Verdict("needs-approval", tier, f"tier {tier} needs a human approval in {mode} mode")
