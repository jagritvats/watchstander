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
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .policy import CATALOG, MODES, TARGETS, Mode
from .tools.kube import KINDS

REPLICA_CEILING = 50
RESOURCE_RATIO_CEILING = 4.0
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
WorkloadKind = Literal["Deployment", "StatefulSet"]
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


class ResourceBounds(_Strict):
    """Ratio bounds for set-resources relative to the container's current limit."""

    min_ratio: float = Field(0.5, gt=0.0, le=1.0)
    max_ratio: float = Field(2.0, gt=1.0, le=RESOURCE_RATIO_CEILING)


class ConfigTarget(_Strict):
    """One ConfigMap and the exact keys set-config may touch (never Secrets)."""

    name: str
    allowed_keys: tuple[str, ...] = ()

    @field_validator("name")
    @classmethod
    def _valid_cm(cls, v: str) -> str:
        return _k8s_name(v)

    @field_validator("allowed_keys")
    @classmethod
    def _non_empty_keys(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            raise ValueError("configmap.allowed_keys must name at least one key")
        return v


class DlqJob(_Strict):
    """One-shot Kubernetes Job spec for replay-dlq (no kubectl exec)."""

    image: str
    command: tuple[str, ...] = ()


class LabelSelector(_Strict):
    """Select workloads by Kubernetes labels (weaker RBAC lock than resourceNames)."""

    match_labels: dict[str, str] = Field(
        validation_alias=AliasChoices("match_labels", "matchLabels")
    )

    @field_validator("match_labels")
    @classmethod
    def _non_empty_labels(cls, v: dict[str, str]) -> dict[str, str]:
        if not v:
            raise ValueError("selector.match_labels must contain at least one label")
        return v

    def matches(self, labels: Mapping[str, str] | None) -> bool:
        if not labels:
            return False
        return all(labels.get(k) == val for k, val in self.match_labels.items())


class Target(_Strict):
    """A workload (Deployment or StatefulSet) the agent may change, by name or label selector."""

    name: str | None = None
    selector: LabelSelector | None = None
    namespace: str | None = None
    kind: WorkloadKind = "Deployment"
    #: Kinds allowed on this target. None: every enabled kind.
    actions: tuple[str, ...] | None = None
    #: A stricter mode for this target only (read-only < approve-all < auto-tier1).
    mode: Mode | None = None
    replicas: Replicas = Replicas()
    resources: ResourceBounds = ResourceBounds()
    configmap: ConfigTarget | None = None
    hpa: str | None = None
    dlq_job: DlqJob | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _k8s_name(v) if v is not None else None

    @field_validator("namespace")
    @classmethod
    def _valid_target_ns(cls, v: str | None) -> str | None:
        return _k8s_name(v) if v is not None else None

    @field_validator("hpa")
    @classmethod
    def _valid_hpa(cls, v: str | None) -> str | None:
        return _k8s_name(v) if v is not None else None

    @model_validator(mode="after")
    def _name_or_selector(self) -> Target:
        if (self.name is None) == (self.selector is None):
            raise ValueError("each target must set exactly one of 'name' or 'selector'")
        return self

    @property
    def label(self) -> str:
        if self.name is not None:
            return self.name
        assert self.selector is not None
        pairs = ",".join(f"{k}={v}" for k, v in sorted(self.selector.match_labels.items()))
        return f"selector({pairs})"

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

    @model_validator(mode="after")
    def _non_empty_window(self) -> FreezeWindow:
        if self.start == self.end:
            raise ValueError(f"freeze start and end cannot be equal ({self.start!r})")
        return self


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
    #: Auto-discover installed packages exposing the `watchstander.rules` entry-point group.
    #: Off by default (explicit opt-in so ambient packages cannot inject rules unexpectedly).
    load_entry_points: bool = False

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
    #: Reject PromQL / LogQL queries that explicitly filter a namespace outside all_namespaces.
    enforce_namespace_queries: bool = False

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


class NotificationSettings(_Strict):
    webhook_url_env: str | None = None
    slack_webhook_env: str | None = None
    public_url: str = ""


RbacMismatchPolicy = Literal["refuse", "read-only"]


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
    #: Per alert: PromQL that must return data, every value non-zero, before "recovered". It
    #: shows the data behind the alert is still collected: an alert whose scrape was dropped
    #: resolves for lack of data and would otherwise pass as recovered.
    coverage: dict[str, Annotated[str, Field(min_length=1)]] = {}
    #: Also require that no scrape job in the scope's namespaces has fewer targets up than just
    #: before the action (`count by (job) (up{namespace=...} == 1)`). Catches a dropped scrape
    #: for every alert, and partial scrape loss that makes a sum() signal look like progress.
    check_scrape_targets: bool = True

    @model_validator(mode="after")
    def _ordered(self) -> RecoverySettings:
        if self.hold_seconds >= self.max_seconds:
            raise ValueError("hold_seconds must be shorter than max_seconds")
        return self


class Scope(_Strict):
    version: Literal[1] = 1
    namespace: str = "shop"
    #: Optional list of namespaces when guarding more than one; defaults to `(namespace,)`.
    namespaces: tuple[str, ...] | None = None
    mode: Mode = "approve-all"
    kinds: dict[str, KindSettings] = {}
    targets: tuple[Target, ...] = tuple(Target(name=t) for t in sorted(TARGETS))
    policy: PolicySettings = PolicySettings()
    read: ReadSettings = ReadSettings()
    system: SystemSettings = SystemSettings()
    budget: Budget = Budget()
    dry_run_first: bool = False
    #: Refuse spec-mutating actions that fight GitOps self-heal (ArgoCD/Flux).
    gitops_safe_only: bool = False
    rbac_check_on_startup: bool = False
    on_rbac_mismatch: RbacMismatchPolicy = "refuse"
    state_db: str | None = None
    draft_inbox_dir: str | None = None
    notifications: NotificationSettings = NotificationSettings()
    #: Require bearer token on GET /, /incidents*, /approvals* (healthz stays open).
    require_auth_for_reads: bool = False
    #: Trusted reverse-proxy header (e.g. X-Forwarded-Email) for approver identity.
    approvals_identity_header: str | None = None
    #: The floor: how long to wait for recovery when nothing shows progress.
    recovery_timeout_seconds: float = Field(120, gt=0)
    recovery: RecoverySettings = RecoverySettings()
    approval_timeout_seconds: float = Field(600, gt=0)
    #: Incidents investigated at once; more are refused (each has its own model budget).
    max_open_incidents: int = Field(5, ge=1)
    #: Terminal incidents kept in memory before oldest are evicted (SQLite keeps all).
    max_retained_incidents: int = Field(200, ge=1)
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

    @field_validator("namespaces")
    @classmethod
    def _valid_namespaces(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("namespaces must not be empty")
        for ns in v:
            _k8s_name(ns)
        return v

    @property
    def all_namespaces(self) -> tuple[str, ...]:
        return self.namespaces if self.namespaces is not None else (self.namespace,)

    @property
    def default_namespace(self) -> str:
        return self.all_namespaces[0]

    @model_validator(mode="after")
    def _targets_in_namespaces(self) -> Scope:
        allowed = set(self.all_namespaces)
        seen: set[tuple[str, str]] = set()
        for t in self.targets:
            eff_ns = t.namespace or self.default_namespace
            if eff_ns not in allowed:
                raise ValueError(
                    f"target {t.label} namespace {eff_ns!r} is not in {sorted(allowed)}"
                )
            if t.name is not None:
                key = (eff_ns, t.name)
                if key in seen:
                    raise ValueError(f"targets listed twice: {t.name} (in {eff_ns})")
                seen.add(key)
        return self

    @field_validator("kinds")
    @classmethod
    def _kinds(cls, v: dict[str, KindSettings]) -> dict[str, KindSettings]:
        for kind, s in v.items():
            base = CATALOG.get(kind)
            if base is None:
                raise ValueError(f"unknown action kind {kind!r}; known: {', '.join(CATALOG)}")
            if base == 0:
                raise ValueError(f"{kind}: tier-0 actions are always allowed and cannot be changed")
            if base >= 3 and s.enabled:
                raise ValueError(f"{kind}: tier-3 kinds cannot be enabled")
            if s.tier is not None and s.tier < base:
                raise ValueError(f"{kind}: tier {s.tier} is below its built-in tier {base}")
        return v

    @field_validator("targets")
    @classmethod
    def _unique(cls, v: tuple[Target, ...]) -> tuple[Target, ...]:
        keys = [(t.namespace, t.name) for t in v if t.name is not None]
        dup = sorted({n for _, n in keys if keys.count((_, n)) > 1})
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

    def target(
        self,
        name: str | None,
        *,
        namespace: str | None = None,
        labels: Mapping[str, str] | None = None,
        kind: WorkloadKind | None = None,
    ) -> Target | None:
        if name is None:
            return None
        named = [
            t
            for t in self.targets
            if t.name == name
            and (kind is None or t.kind == kind)
            and (namespace is None or (t.namespace or self.default_namespace) == namespace)
        ]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            # Ambiguous across namespaces when caller omitted namespace: fail closed.
            return None
        if labels:
            matched = [
                t
                for t in self.targets
                if t.selector is not None
                and (kind is None or t.kind == kind)
                and (namespace is None or (t.namespace or self.default_namespace) == namespace)
                and t.selector.matches(labels)
            ]
            if len(matched) == 1:
                return matched[0]
            if len(matched) > 1:
                # Overlapping selectors: pick the strictest mode (fail safe, never widen).
                rank = {m: i for i, m in enumerate(MODES)}
                return min(
                    matched,
                    key=lambda t: rank[narrower(self.mode, t.mode)],
                )
        return None

    @property
    def has_selectors(self) -> bool:
        return any(t.selector is not None for t in self.targets)

    @property
    def target_names(self) -> tuple[str, ...]:
        return tuple(t.label for t in self.targets)

    def proposable(self, executable: frozenset[str] | None = None) -> tuple[str, ...]:
        """Kinds worth offering the model: enabled, below tier 3, allowed on some target, and
        runnable by the executor when it says what it can run."""
        out = []
        for kind, base in CATALOG.items():
            if base == 0 or max(base, self.tier_of(kind)) >= 3 or not self.enabled(kind):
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
