"""Policy you can build and extend, without giving up "policy decides, the model proposes".

`policy.decide` is the core: ceilings and the mode, table- and mutation-tested. A `Policy` runs
the core first and then a chain of **rules**. A rule looks at one `Request` (the proposed action,
the scope, the action history, the time) and returns either None (no opinion) or a restriction:
`deny` or `needs-approval`. The strictest answer wins. Rules can only restrict:

- a rule cannot allow anything: returning "allow" is treated as a bug and denies (fail closed);
- a rule that raises denies, naming the rule;
- once the core denies, no rule runs.

So adding a rule can never make the agent do more than it did without it (a property test
checks this over random rules).

Where rules come from, in order:

1. built in, configured by the scope's `policy:` block: a per-incident action cap, a cooldown per
   target, one action at a time per target across incidents, replica bounds, change freezes;
2. declarative `policy.rules` in the scope file (match kinds / targets / tier, then restrict);
3. Python plugins listed in `policy.plugins` as "module:attr", either a function decorated with
   `@rule` or a factory `(scope) -> iterable of rules`;
4. rules added in code with `Policy.builder(scope).add(...)`.

    from watchstander.rules import Policy, Request, rule

    @rule("no-restarts-at-peak")
    def no_restarts_at_peak(req: Request):
        if req.kind == "rollout-restart" and 17 <= req.now.hour < 20:
            return "needs-approval", "peak hours: a person decides"
        return None

    policy = Policy.builder(scope).add(no_restarts_at_peak).build()
"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .policy import SPEC_MUTATING, Mode, Verdict, decide
from .scope import DEFAULT_SCOPE, WEEKDAYS, FreezeWindow, RuleSpec, Scope, Target

_RANK = {"allow": 0, "needs-approval": 1, "deny": 2}


# ---- history: what was done, shared across incidents ---------------------------------------


@dataclass(frozen=True)
class PastAction:
    incident: str
    kind: str
    target: str | None
    at: float
    executed: bool
    namespace: str = ""


def _target_key(target: str | None, namespace: str | None) -> str:
    if not target:
        return ""
    return f"{namespace}/{target}" if namespace else target


class ActionHistory:
    """Thread-safe record of actions, and which incident is acting on which target right now.

    One per service: cooldowns and the one-at-a-time lock see every incident. When backed by a
    `StateStore`, past actions are restored on startup so cooldowns survive restarts."""

    def __init__(self, clock: Callable[[], float] = time.time, store: Any = None) -> None:
        self.clock = clock
        self._store = store
        self._lock = threading.Lock()
        self._done: list[PastAction] = []
        if store is not None:
            allowed = {"incident", "kind", "target", "at", "executed", "namespace"}
            for row in store.load_history():
                clean = {k: v for k, v in row.items() if k in allowed}
                self._done.append(PastAction(**clean))
        self._busy: dict[str, str] = {}

    def snapshot(self) -> tuple[tuple[PastAction, ...], dict[str, str]]:
        with self._lock:
            return tuple(self._done), dict(self._busy)

    def claim(self, target: str, incident: str, *, namespace: str = "") -> bool:
        """Take the target for this incident; False if another incident holds it."""
        key = _target_key(target, namespace)
        with self._lock:
            holder = self._busy.get(key)
            if holder is not None and holder != incident:
                return False
            self._busy[key] = incident
            return True

    def release(self, target: str, incident: str, *, namespace: str = "") -> None:
        """Release a claimed target without recording a PastAction (e.g. post-claim deny)."""
        key = _target_key(target, namespace)
        with self._lock:
            if self._busy.get(key) == incident:
                del self._busy[key]

    def finish(
        self, incident: str, kind: str, target: str, *, executed: bool, namespace: str = ""
    ) -> None:
        key = _target_key(target, namespace)
        rec = PastAction(incident, kind, target, self.clock(), executed, namespace)
        with self._lock:
            self._done.append(rec)
            if self._busy.get(key) == incident:
                del self._busy[key]
        if self._store is not None:
            self._store.record_action(rec)


# ---- the request a rule sees ---------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    kind: str
    target: str | None
    mode: str
    tier: int
    incident: str
    params: Mapping[str, Any]
    scope: Scope
    history: tuple[PastAction, ...]
    busy: Mapping[str, str]
    now: datetime  # timezone-aware, UTC
    namespace: str = ""
    labels: Mapping[str, str] | None = None
    resolved_target: Target | None = None

    def actions_this_incident(self) -> list[PastAction]:
        return [a for a in self.history if a.incident == self.incident]


Opinion = tuple[str, str] | Verdict | None


class Rule(Protocol):
    name: str

    def __call__(self, req: Request) -> Opinion: ...


def rule(name: str) -> Callable[[Callable[[Request], Opinion]], Rule]:
    """Mark a function as a rule. It returns None, or ("deny" | "needs-approval", reason)."""

    def wrap(fn: Callable[[Request], Opinion]) -> Rule:
        fn.name = name  # type: ignore[attr-defined]
        fn.is_watchstander_rule = True  # type: ignore[attr-defined]
        return fn  # type: ignore[return-value]

    return wrap


# ---- built-in rules ------------------------------------------------------------------------


def max_actions_per_incident(n: int | None) -> Rule:
    @rule("max-actions-per-incident")
    def check(req: Request) -> Opinion:
        if n is None:
            return None
        done = len(req.actions_this_incident())
        if done >= n:
            return "deny", f"this incident already took {done} action(s); the cap is {n}"
        return None

    return check


def cooldown(seconds: float) -> Rule:
    @rule("cooldown")
    def check(req: Request) -> Opinion:
        if seconds <= 0 or req.target is None:
            return None
        now = req.now.timestamp()
        recent = [
            a
            for a in req.history
            if a.target == req.target
            and (not req.namespace or not a.namespace or a.namespace == req.namespace)
            and a.executed
            and now - a.at < seconds
        ]
        if recent:
            ago = now - max(a.at for a in recent)
            return "deny", (
                f"{req.target} was changed {ago:.0f}s ago; cooldown is {seconds:.0f}s. "
                "Wait, or escalate to a human"
            )
        return None

    return check


@rule("one-action-per-target")
def one_action_per_target(req: Request) -> Opinion:
    key = _target_key(req.target, req.namespace)
    holder = req.busy.get(key) or (req.busy.get(req.target or "") if not req.namespace else None)
    if holder is not None and holder != req.incident:
        return "deny", f"{req.target} is being changed by {holder}; one action at a time"
    return None


def _req_target(req: Request) -> Target | None:
    if req.resolved_target is not None:
        return req.resolved_target
    return req.scope.target(req.target, namespace=req.namespace or None, labels=req.labels)


@rule("replica-bounds")
def replica_bounds(req: Request) -> Opinion:
    if req.kind == "scale-deployment" and "replicas" in req.params:
        t = _req_target(req)
        n = req.params["replicas"]
        if t is None or not isinstance(n, int) or isinstance(n, bool):
            return "deny", f"replicas must be a whole number, not {n!r}"
        if not t.replicas.min <= n <= t.replicas.max:
            return "deny", (
                f"{n} replicas is outside {t.label}'s bounds {t.replicas.min}..{t.replicas.max}"
            )
    if req.kind == "hpa-bounds":
        t = _req_target(req)
        if t is None:
            return "deny", f"target {req.target!r} is not in scope for hpa-bounds"
        lo = req.params.get("min_replicas")
        hi = req.params.get("max_replicas")
        if lo is None and hi is None:
            return "deny", "hpa-bounds requires min_replicas or max_replicas"
        for label, val in (("min_replicas", lo), ("max_replicas", hi)):
            if val is None:
                continue
            if not isinstance(val, int) or isinstance(val, bool):
                return "deny", f"{label} must be a whole number, not {val!r}"
            if not t.replicas.min <= val <= t.replicas.max:
                return "deny", (
                    f"{label}={val} is outside {t.label}'s bounds "
                    f"{t.replicas.min}..{t.replicas.max}"
                )
        if lo is not None and hi is not None and lo > hi:
            return "deny", f"min_replicas ({lo}) cannot exceed max_replicas ({hi})"
    return None


@rule("config-key-allowed")
def config_key_allowed(req: Request) -> Opinion:
    if req.kind != "set-config":
        return None
    t = _req_target(req)
    if t is None or t.configmap is None:
        return "deny", f"{req.target} has no allowlisted configmap in this scope"
    key = req.params.get("key")
    if not isinstance(key, str) or key not in t.configmap.allowed_keys:
        return "deny", (
            f"key {key!r} is not in {t.label}'s allowed configmap keys "
            f"({', '.join(t.configmap.allowed_keys)})"
        )
    if not isinstance(req.params.get("value"), str):
        return "deny", "set-config requires a string value"
    return None


@rule("action-params-valid")
def action_params_valid(req: Request) -> Opinion:
    if req.kind == "set-resources" and not req.params.get("memory") and not req.params.get("cpu"):
        return "deny", "set-resources requires memory and/or cpu limit"
    if req.kind == "replay-dlq":
        t = _req_target(req)
        if t is None or t.dlq_job is None:
            return "deny", f"{req.target} has no dlq_job configured in this scope"
    if req.kind == "delete-pod":
        pod = req.params.get("pod")
        if not isinstance(pod, str) or not pod.strip():
            return "deny", "delete-pod requires a pod name"
    return None


def in_window(w: FreezeWindow, now: datetime) -> bool:
    local = now.astimezone(ZoneInfo(w.timezone))
    hhmm = local.strftime("%H:%M")
    today = WEEKDAYS[local.weekday()]
    if w.start <= w.end:
        return today in w.days and w.start <= hhmm < w.end
    # Crosses midnight (e.g. fri 22:00 -> sat 06:00): post-midnight belongs to yesterday's day.
    yesterday = WEEKDAYS[(local.weekday() - 1) % 7]
    return (today in w.days and hhmm >= w.start) or (yesterday in w.days and hhmm < w.end)


def freeze(w: FreezeWindow) -> Rule:
    @rule(f"freeze:{w.reason}")
    def check(req: Request) -> Opinion:
        return (
            (w.then, f"{w.reason} ({w.start}-{w.end} {w.timezone})")
            if in_window(w, req.now)
            else None
        )

    return check


def declarative(spec: RuleSpec) -> Rule:
    @rule(spec.name)
    def check(req: Request) -> Opinion:
        if spec.kinds is not None and req.kind not in spec.kinds:
            return None
        if spec.targets is not None and req.target not in spec.targets:
            return None
        if spec.min_tier is not None and req.tier < spec.min_tier:
            return None
        return spec.then, spec.reason or f"rule {spec.name}"

    return check


def gitops_safe_only(enabled: bool) -> Rule:
    @rule("gitops-safe-only")
    def check(req: Request) -> Opinion:
        if enabled and req.kind in SPEC_MUTATING:
            return (
                "deny",
                f"{req.kind} mutates cluster specs and conflicts with GitOps self-heal; "
                "use a GitOps-safe action or escalate",
            )
        return None

    return check


def _plugin_allowed(mod_name: str) -> bool:
    raw = os.environ.get("WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES", "").strip()
    if not raw:
        return True
    prefixes = [p.strip().rstrip(".") for p in raw.split(",") if p.strip()]
    if not prefixes:
        return True
    return any(mod_name == p or mod_name.startswith(f"{p}.") for p in prefixes)


def _coerce_plugin_obj(obj: Any, scope: Scope, source: str) -> list[Rule]:
    if getattr(obj, "is_watchstander_rule", False):
        return [obj]
    if not callable(obj):
        raise TypeError(f"plugin {source} is neither a @rule nor a factory")
    made = obj(scope)
    rules = [made] if getattr(made, "is_watchstander_rule", False) else list(made)
    for r in rules:
        if not getattr(r, "is_watchstander_rule", False):
            raise TypeError(f"plugin {source} returned {r!r}, which is not a @rule")
    return rules


def load_plugin(ref: str, scope: Scope) -> list[Rule]:
    mod_name, _, attr = ref.partition(":")
    if not _plugin_allowed(mod_name):
        raise PermissionError(
            f"plugin module {mod_name!r} is not in WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES"
        )
    parts = attr.split(".")
    if any(not p or p.startswith("_") for p in parts):
        raise PermissionError(f"plugin attribute {attr!r} may not traverse private attributes")
    obj: Any = importlib.import_module(mod_name)
    for part in parts:
        obj = getattr(obj, part)
    return _coerce_plugin_obj(obj, scope, ref)


ENTRY_POINT_GROUP = "watchstander.rules"


def load_entry_point_rules(scope: Scope, *, group: str = ENTRY_POINT_GROUP) -> list[Rule]:
    """Load rules shipped by installed packages under the `watchstander.rules` entry-point group."""
    rules: list[Rule] = []
    eps = importlib.metadata.entry_points(group=group)
    for ep in sorted(eps, key=lambda e: e.name):
        ep_mod = getattr(ep, "module", "") or str(getattr(ep, "value", "")).partition(":")[0]
        if ep_mod and not _plugin_allowed(ep_mod):
            raise PermissionError(
                f"entry-point {group}:{ep.name} ({ep_mod!r}) is not in "
                "WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES"
            )
        rules += _coerce_plugin_obj(ep.load(), scope, f"entry-point {group}:{ep.name}")
    return rules


def builtin_rules(scope: Scope) -> list[Rule]:
    p = scope.policy
    return [
        max_actions_per_incident(p.limits.max_actions_per_incident),
        cooldown(p.limits.cooldown_seconds),
        one_action_per_target,
        replica_bounds,
        config_key_allowed,
        action_params_valid,
        gitops_safe_only(scope.gitops_safe_only),
        *(freeze(w) for w in p.freeze),
        *(declarative(s) for s in p.rules),
    ]


# ---- the engine ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    scope: Scope = DEFAULT_SCOPE
    rules: tuple[Rule, ...] = ()
    clock: Callable[[], float] = field(default=time.time, compare=False)

    @classmethod
    def from_scope(cls, scope: Scope = DEFAULT_SCOPE, **kw: Any) -> Policy:
        """Built-in, declarative and plugin rules, as the scope configures them."""
        return cls.builder(scope).build(**kw)

    @classmethod
    def builder(cls, scope: Scope = DEFAULT_SCOPE) -> PolicyBuilder:
        return PolicyBuilder(scope)

    @property
    def rule_names(self) -> tuple[str, ...]:
        return tuple(r.name for r in self.rules)

    def decide(
        self,
        kind: str,
        target: str | None,
        mode: Mode,
        *,
        executable: frozenset[str] | None = None,
        params: Mapping[str, Any] | None = None,
        incident: str = "",
        history: ActionHistory | None = None,
        namespace: str | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> Verdict:
        core = decide(
            kind,
            target,
            mode,
            executable,
            self.scope,
            namespace=namespace,
            labels=labels,
        )
        if core.decision == "deny" or core.tier == 0:
            return core
        resolved = self.scope.target(target, namespace=namespace, labels=labels)
        eff_ns = (
            namespace
            or (resolved.namespace if resolved is not None and resolved.namespace else None)
            or (self.scope.default_namespace if len(self.scope.all_namespaces) > 1 else "")
        )
        done, busy = history.snapshot() if history is not None else ((), {})
        req = Request(
            kind=kind,
            target=target,
            mode=mode,
            tier=core.tier,
            incident=incident,
            params=dict(params or {}),
            scope=self.scope,
            history=done,
            busy=busy,
            now=datetime.fromtimestamp(self.clock(), UTC),
            namespace=eff_ns,
            labels=labels,
            resolved_target=resolved,
        )
        verdict = core
        for r in self.rules:
            got = _opinion(r, req, core.tier)
            if got is not None and _RANK[got.decision] > _RANK[verdict.decision]:
                verdict = got
            if verdict.decision == "deny":
                break
        return verdict


def _opinion(r: Rule, req: Request, tier: int) -> Verdict | None:
    name = getattr(r, "name", getattr(r, "__name__", "rule"))
    try:
        out = r(req)
    except Exception as e:  # fail closed: a broken rule must not become a silent allow
        return Verdict("deny", tier, f"rule {name} failed ({type(e).__name__}: {e}); denied")
    if out is None:
        return None
    decision, reason = (out.decision, out.reason) if isinstance(out, Verdict) else out
    if decision not in ("deny", "needs-approval"):
        return Verdict("deny", tier, f"rule {name} answered {decision!r}; rules can only restrict")
    return Verdict(decision, tier, f"{name}: {reason}")  # type: ignore[arg-type]


class PolicyBuilder:
    """Assemble a policy: the scope's rules, then any you add, in order."""

    def __init__(self, scope: Scope = DEFAULT_SCOPE) -> None:
        self.scope = scope
        self._rules: list[Rule] = []
        self._builtin = True
        self._plugins = True

    def without_builtin_rules(self) -> PolicyBuilder:
        """Only for tests and experiments: drops limits, cooldown, freezes and scope rules."""
        self._builtin = False
        return self

    def without_plugins(self) -> PolicyBuilder:
        self._plugins = False
        return self

    def add(self, *rules: Rule) -> PolicyBuilder:
        for r in rules:
            if not getattr(r, "is_watchstander_rule", False):
                raise TypeError(f"{r!r} is not a rule; decorate it with @rule(name)")
        self._rules.extend(rules)
        return self

    def deny_when(self, name: str, *, reason: str = "", **match: Any) -> PolicyBuilder:
        return self.add(declarative(RuleSpec(name=name, then="deny", reason=reason, **match)))

    def require_approval_when(self, name: str, *, reason: str = "", **match: Any) -> PolicyBuilder:
        return self.add(
            declarative(RuleSpec(name=name, then="needs-approval", reason=reason, **match))
        )

    def build(self, **kw: Any) -> Policy:
        rules: list[Rule] = []
        if self._builtin:
            rules += builtin_rules(self.scope)
        if self._plugins:
            if self.scope.policy.load_entry_points:
                rules += load_entry_point_rules(self.scope)
            for ref in self.scope.policy.plugins:
                rules += load_plugin(ref, self.scope)
        rules += self._rules
        return Policy(self.scope, tuple(rules), **kw)


def explain(policy: Policy, kind: str, target: str | None, mode: Mode, **kw: Any) -> dict[str, Any]:
    """The verdict and every rule's opinion, for `watchstander config explain`."""
    v = policy.decide(kind, target, mode, **kw)
    core = decide(
        kind,
        target,
        mode,
        kw.get("executable"),
        policy.scope,
        namespace=kw.get("namespace"),
        labels=kw.get("labels"),
    )
    return {
        "decision": v.decision,
        "tier": v.tier,
        "reason": v.reason,
        "core": {"decision": core.decision, "reason": core.reason},
        "rules": list(policy.rule_names),
    }


__all__ = [
    "ActionHistory",
    "PastAction",
    "Policy",
    "PolicyBuilder",
    "Request",
    "Rule",
    "builtin_rules",
    "explain",
    "rule",
]
