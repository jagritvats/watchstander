"""What the agent may look at and change, read from a file instead of the code.

A `Scope` is validated once at startup and then frozen. The one rule it obeys: **configuration
may narrow what the code allows, never widen it.** The ceilings live in code and a scope that
tries to pass them fails to load, naming the setting:

- action kinds come from `policy.CATALOG`; an unknown kind is an error;
- a kind's tier may be raised (a restart that needs approval), never lowered;
- tier-3 kinds (purge, delete) can never be enabled or allowed on a target;
- readable Kubernetes kinds come from `tools.kube.KINDS`; secrets can never be read;
- a per-target mode may only be stricter than the global one;
- replica bounds stay under `REPLICA_CEILING`.

With no file, `DEFAULT_SCOPE` reproduces the built-in behaviour (the shop demo) exactly.

    watchstander config check --config watchstander.yaml
    watchstander config explain rollout-restart ledger-service --config watchstander.yaml
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .policy import CATALOG, MODES, TARGETS, Mode
from .tools.kube import KINDS

REPLICA_CEILING = 50
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Restriction = Literal["deny", "needs-approval"]

DEFAULT_SUMMARY = "a small payments system"
DEFAULT_DESCRIPTION = """\
- ledger-service (Java, Spring Boot): HTTP API that stores orders in Postgres (Hikari pool) and
  publishes an event per order to Kafka topic orders.placed.
- settlement-worker (Java, Spring Kafka): consumes orders.placed (consumer group settlement), calls
  pricing-api for FX rates, writes settlements to Postgres. Retries go through retry topics; events
  that keep failing go to orders.placed-dlt.
- pricing-api (Python, FastAPI): FX rates, cached in Redis (reached through redis-proxy).
- postgres (reached through postgres-proxy), redis, kafka (Strimzi, cluster "events"), and
  loadgen (steady synthetic traffic).
Observability: Prometheus metrics, Loki logs (label service_name), Tempo traces."""
DEFAULT_COMPONENTS = (
    "ledger-service",
    "settlement-worker",
    "pricing-api",
    "postgres",
    "redis",
    "kafka",
    "loadgen",
)


class ScopeError(ValueError):
    """The scope file is invalid or tries to widen a ceiling. The message names the setting."""


class _Strict(BaseModel):
    # Unknown keys are errors: a typo such as `mod: auto-tier1` must not be silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


def _k8s_name(v: str) -> str:
    if not _NAME.match(v):
        raise ValueError(f"not a valid Kubernetes name: {v!r}")
    return v


def _known_kind(kind: str) -> str:
    if kind not in CATALOG:
        raise ValueError(f"unknown action kind {kind!r}; known: {', '.join(CATALOG)}")
    return kind


class Replicas(_Strict):
    min: int = Field(1, ge=0)
    max: int = Field(6, ge=1, le=REPLICA_CEILING)

    @model_validator(mode="after")
    def _ordered(self) -> Replicas:
        if self.min > self.max:
            raise ValueError(f"replicas.min ({self.min}) is above replicas.max ({self.max})")
        return self


class Target(_Strict):
    """A Deployment the agent may change, and how."""

    name: str
    #: Kinds allowed on this target. None: every enabled kind.
    actions: tuple[str, ...] | None = None
    #: A stricter mode for this target only (read-only < approve-all < auto-tier1).
    mode: Mode | None = None
    replicas: Replicas = Replicas()

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        return _k8s_name(v)

    @field_validator("actions")
    @classmethod
    def _actions(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        for kind in v or ():
            _known_kind(kind)
            if CATALOG[kind] >= 3:
                raise ValueError(f"{kind} is irreversible (tier 3) and can never be allowed")
        return v

    def allows(self, kind: str) -> bool:
        return self.actions is None or kind in self.actions


class KindSettings(_Strict):
    #: False switches the kind off everywhere. True is refused for tier-3 kinds.
    enabled: bool | None = None
    #: Raise the tier (1 -> 2 makes it need approval). Lowering is refused.
    tier: int | None = Field(None, ge=1, le=3)


class Limits(_Strict):
    """Off by default so the built-in behaviour is unchanged; the examples and the chart turn
    them on (3 actions, 10 minutes)."""

    max_actions_per_incident: int | None = Field(None, ge=1)
    cooldown_seconds: float = Field(0, ge=0)


class FreezeWindow(_Strict):
    """A change freeze: during it, actions are denied (or need approval)."""

    days: tuple[Weekday, ...] = WEEKDAYS
    start: str = "00:00"
    end: str = "24:00"
    timezone: str = "UTC"
    then: Restriction = "deny"
    reason: str = "change freeze"

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if v != "24:00" and not _HHMM.match(v):
            raise ValueError(f"time must be HH:MM, not {v!r}")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(v)
        except Exception as e:
            raise ValueError(f"unknown timezone {v!r}") from e
        return v


class RuleSpec(_Strict):
    """A declarative rule: when every given condition matches, restrict the action."""

    name: str
    kinds: tuple[str, ...] | None = None
    targets: tuple[str, ...] | None = None
    min_tier: int | None = Field(None, ge=1, le=2)
    then: Restriction = "needs-approval"
    reason: str = ""

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        for kind in v or ():
            _known_kind(kind)
        return v


class PolicySettings(_Strict):
    limits: Limits = Limits()
    freeze: tuple[FreezeWindow, ...] = ()
    rules: tuple[RuleSpec, ...] = ()
    #: Python rules, "package.module:attr" (a @rule function or a factory(scope) -> rules).
    #: They run inside the agent: list only code you trust.
    plugins: tuple[str, ...] = ()

    @field_validator("plugins")
    @classmethod
    def _plugins(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for ref in v:
            mod, _, attr = ref.partition(":")
            if not mod or not attr:
                raise ValueError(f"plugin must be 'module:attr', not {ref!r}")
        return v


class ReadSettings(_Strict):
    kinds: tuple[str, ...] = KINDS
    #: Kafka admin tools (kubectl exec into the broker). None: the WATCHSTANDER_KAFKA_TOOLS env.
    kafka: bool | None = None
    knowledge: tuple[str, ...] = ("runbooks",)

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for kind in v:
            if kind in ("secrets", "secret"):
                raise ValueError("secrets are never readable")
            if kind not in KINDS:
                raise ValueError(f"{kind!r} is not a readable kind; allowed: {', '.join(KINDS)}")
        if not v:
            raise ValueError("at least one readable kind is needed")
        return v


class SystemSettings(_Strict):
    """What the model is told about the system it guards."""

    summary: str = DEFAULT_SUMMARY
    description: str = DEFAULT_DESCRIPTION
    #: Components a diagnosis may name. "none" (nothing is wrong) is always added.
    components: tuple[str, ...] = DEFAULT_COMPONENTS

    @property
    def diagnosable(self) -> tuple[str, ...]:
        return (*[c for c in self.components if c != "none"], "none")


class Budget(_Strict):
    max_usd: str = "1.00"
    max_tool_calls: int = Field(60, ge=1)
    max_wall_seconds: float = Field(900, gt=0)


class SignalSpec(_Strict):
    """How far an alert is from recovered: one PromQL value and the side that is better."""

    promql: str = Field(min_length=1)
    direction: Literal["down", "up"] = "down"
    target: float

    def reached(self, v: float) -> bool:
        return v <= self.target if self.direction == "down" else v >= self.target

    def _distance(self, ref: float) -> float:
        return max(abs(ref - self.target), 1e-9)

    def better(self, v: float, ref: float, min_progress: float) -> bool:
        """v is closer to the target than ref, by more than min_progress of the distance."""
        if self.reached(ref):
            return False
        step = min_progress * self._distance(ref)
        return v < ref - step if self.direction == "down" else v > ref + step

    def worse_by(self, v: float, ref: float, margin: float) -> bool:
        """v is further from the target than ref, by more than margin of ref's distance. A value
        still at target is never worse; from a baseline at target, any clear miss is."""
        if self.reached(v):
            return False
        if self.reached(ref):
            ref = self.target
        step = margin * self._distance(ref)
        return v > ref + step if self.direction == "down" else v < ref - step


class RecoverySettings(_Strict):
    """How the agent decides an action worked (see watchstander.recovery). The floor is the
    scope's recovery_timeout_seconds; while the alert's signal improves the check waits longer,
    up to max_seconds."""

    max_seconds: float = Field(900, gt=0)
    #: The page (and the signal) must stay recovered this long; a flap restarts it.
    hold_seconds: float = Field(60, ge=0)
    #: Past the floor, give up once the signal has not improved for this long.
    stall_seconds: float = Field(120, gt=0)
    #: Ignore the signal getting worse this soon after the action (a rollout's own churn).
    settle_seconds: float = Field(60, ge=0)
    #: An improvement counts when it closes at least this share of the remaining distance.
    min_progress: float = Field(0.02, ge=0, lt=1)
    #: Harm: the signal ends further from target than at the action by this share of the distance.
    worsen_margin: float = Field(0.5, gt=0)
    #: Undo an action whose recovery merely timed out (no harm seen). Off: a person decides.
    undo_on_timeout: bool = False
    signals: dict[str, SignalSpec] = {}

    @model_validator(mode="after")
    def _ordered(self) -> RecoverySettings:
        if self.hold_seconds >= self.max_seconds:
            raise ValueError("hold_seconds must be shorter than max_seconds")
        return self


class Scope(_Strict):
    version: Literal[1] = 1
    namespace: str = "shop"
    mode: Mode = "approve-all"
    kinds: dict[str, KindSettings] = {}
    targets: tuple[Target, ...] = tuple(Target(name=t) for t in sorted(TARGETS))
    policy: PolicySettings = PolicySettings()
    read: ReadSettings = ReadSettings()
    system: SystemSettings = SystemSettings()
    budget: Budget = Budget()
    #: The floor: how long to wait for recovery when nothing shows progress.
    recovery_timeout_seconds: float = Field(120, gt=0)
    recovery: RecoverySettings = RecoverySettings()
    approval_timeout_seconds: float = Field(600, gt=0)
    #: Incidents investigated at once; more are refused (each has its own model budget).
    max_open_incidents: int = Field(5, ge=1)
    #: Alerts are one incident when these labels agree (alertname always counts).
    dedup_labels: tuple[str, ...] = ("service", "namespace")

    @model_validator(mode="after")
    def _recovery_window(self) -> Scope:
        if self.recovery.max_seconds < self.recovery_timeout_seconds:
            raise ValueError(
                f"recovery.max_seconds ({self.recovery.max_seconds:.0f}) is below "
                f"recovery_timeout_seconds ({self.recovery_timeout_seconds:.0f})"
            )
        return self

    @field_validator("namespace")
    @classmethod
    def _valid_namespace(cls, v: str) -> str:
        return _k8s_name(v)

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, v: dict[str, KindSettings]) -> dict[str, KindSettings]:
        for kind, s in v.items():
            base = CATALOG.get(kind)
            if base is None:
                raise ValueError(f"unknown action kind {kind!r}; known: {', '.join(CATALOG)}")
            if base >= 3 and s.enabled:
                raise ValueError(f"{kind}: tier-3 kinds cannot be enabled")
            if s.tier is not None and s.tier < base:
                raise ValueError(f"{kind}: tier {s.tier} is below its built-in tier {base}")
        return v

    @field_validator("targets")
    @classmethod
    def _unique(cls, v: tuple[Target, ...]) -> tuple[Target, ...]:
        names = [t.name for t in v]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"targets listed twice: {', '.join(dup)}")
        return v

    # ---- what the policy asks -----------------------------------------------------------

    def tier_of(self, kind: str) -> int:
        """The configured tier, or 0 when none is set (the policy takes the max with CATALOG)."""
        s = self.kinds.get(kind)
        return s.tier if s is not None and s.tier is not None else 0

    def enabled(self, kind: str) -> bool:
        s = self.kinds.get(kind)
        return s is None or s.enabled is not False

    def target(self, name: str | None) -> Target | None:
        if name is None:
            return None
        return next((t for t in self.targets if t.name == name), None)

    @property
    def target_names(self) -> tuple[str, ...]:
        return tuple(t.name for t in self.targets)

    def proposable(self, executable: frozenset[str] | None = None) -> tuple[str, ...]:
        """Kinds worth offering the model: enabled, below tier 3, allowed on some target, and
        runnable by the executor when it says what it can run."""
        out = []
        for kind, base in CATALOG.items():
            if max(base, self.tier_of(kind)) >= 3 or not self.enabled(kind):
                continue
            if executable is not None and kind not in executable:
                continue
            if any(t.allows(kind) for t in self.targets):
                out.append(kind)
        return tuple(out)


DEFAULT_SCOPE = Scope()


def narrower(mode: str, override: str | None) -> str:
    """The stricter of two modes. An unknown mode stays unknown, so the policy denies it."""
    if override is None or mode not in MODES:
        return mode
    return MODES[min(MODES.index(mode), MODES.index(override))]


def load_scope(path: str | Path | None = None) -> Scope:
    """Read a scope file (YAML or JSON). No path and no WATCHSTANDER_CONFIG: the default."""
    path = path or os.environ.get("WATCHSTANDER_CONFIG") or None
    if path is None:
        return DEFAULT_SCOPE
    p = Path(path)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except OSError as e:
        raise ScopeError(f"cannot read scope file {p}: {e}") from e
    except yaml.YAMLError as e:
        raise ScopeError(f"{p} is not valid YAML: {e}") from e
    return parse_scope(raw, source=str(p))


def parse_scope(raw: object, *, source: str = "scope") -> Scope:
    if not isinstance(raw, dict):
        raise ScopeError(f"{source}: the top level must be a mapping")
    try:
        return Scope.model_validate(raw)
    except ValidationError as e:
        lines = [
            f"  {'.'.join(str(x) for x in err['loc']) or '(top)'}: {err['msg']}"
            for err in e.errors()
        ]
        raise ScopeError(f"{source} is invalid:\n" + "\n".join(lines)) from None
