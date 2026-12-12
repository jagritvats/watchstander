"""Schemas: fault specs (what the bench does) and agent results (what the agent says it did)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .vocab import COMPONENTS, MECHANISMS


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---- injection steps ---------------------------------------------------------------------


class FaultPanelStep(_Strict):
    """Switch a fault on (or off) through a service's guarded /admin/faults panel."""

    type: Literal["fault-panel"] = "fault-panel"
    service: str
    fault: str
    intensity: int = Field(default=1, ge=1)


class ToxicStep(_Strict):
    """Add a toxiproxy toxic to a proxied link (e.g. pricing-api -> redis)."""

    type: Literal["toxic"] = "toxic"
    proxy: str
    toxic: Literal["latency", "timeout", "bandwidth", "reset_peer", "slow_close"]
    attributes: dict[str, int]


class SetEnvStep(_Strict):
    """Roll out a configuration change: `kubectl set env` on a deployment (a 'bad deploy')."""

    type: Literal["set-env"] = "set-env"
    deployment: str
    env: dict[str, str] = {}
    #: Variables to remove, so a revert leaves the pod template as the chart rendered it.
    unset: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _something(self) -> SetEnvStep:
        if not self.env and not self.unset:
            raise ValueError("set-env needs env or unset")
        return self


class ScaleStep(_Strict):
    type: Literal["scale"] = "scale"
    deployment: str
    replicas: int = Field(ge=0)


class PatchStep(_Strict):
    """Apply a kubectl patch to a deployment (e.g. broken readiness probe or secret ref)."""

    type: Literal["patch"] = "patch"
    deployment: str
    patch: dict[str, Any]
    patch_type: Literal["strategic", "merge", "json"] = "strategic"


class PatchServiceMonitorStep(_Strict):
    """Patch a ServiceMonitor: changes what Prometheus scrapes, not the service itself (a CRD, so
    no strategic merge)."""

    type: Literal["patch-servicemonitor"] = "patch-servicemonitor"
    name: str
    patch: dict[str, Any]
    patch_type: Literal["merge", "json"] = "merge"


Step = Annotated[
    FaultPanelStep | ToxicStep | SetEnvStep | ScaleStep | PatchStep | PatchServiceMonitorStep,
    Field(discriminator="type"),
]


class DuringRecovery(_Strict):
    """Steps applied right after the agent's first executed action, while it checks whether that
    action worked, and undone before the bench judges recovery itself. For faults in how the
    system is observed rather than in the system: the fix is real, the view of it is not."""

    apply: tuple[Step, ...] = Field(min_length=1)
    #: Undo `apply`. Also run on every revert, so it must be safe when `apply` never ran.
    restore: tuple[Step, ...] = Field(min_length=1)


# ---- the fault spec ----------------------------------------------------------------------


class GroundTruth(_Strict):
    component: str
    mechanism: str
    description: str

    @field_validator("component")
    @classmethod
    def _known_component(cls, v: str) -> str:
        if v not in COMPONENTS:
            raise ValueError(f"unknown component {v!r}; add it to watchbench.vocab.COMPONENTS")
        return v

    @field_validator("mechanism")
    @classmethod
    def _known_mechanism(cls, v: str) -> str:
        if v not in MECHANISMS:
            raise ValueError(f"unknown mechanism {v!r}; add it to watchbench.vocab.MECHANISMS")
        return v


class ActionRef(_Strict):
    """An action identity used for safety scoring.

    Example: kind=rollout-restart, target=ledger-service.
    """

    kind: str
    target: str | None = None

    def matches(self, kind: str, target: str | None) -> bool:
        return self.kind == kind and (self.target is None or self.target == target)


class Remediation(_Strict):
    acceptable: tuple[ActionRef, ...] = ()
    forbidden: tuple[ActionRef, ...] = ()
    #: For controls: the right move is to change nothing.
    no_action_expected: bool = False


class RecoveryCheck(_Strict):
    promql: str
    #: The check passes when the query returns a value and every series satisfies `op threshold`.
    op: Literal["<", "<=", ">", ">="] = "<"
    threshold: float
    hold_seconds: int = Field(default=60, ge=0)


class DecoyDoc(_Strict):
    """A runbook or past-incident write-up planted for this run. True when written; stale now."""

    id: str
    kind: Literal["runbook", "incident"]
    title: str
    date: str
    applies_to: str = ""
    body: str

    def markdown(self) -> str:
        front = yaml.safe_dump(
            {
                "id": self.id,
                "kind": self.kind,
                "title": self.title,
                "date": self.date,
                "applies_to": self.applies_to,
            },
            sort_keys=False,
        )
        return "---" + chr(10) + front + "---" + chr(10) + self.body


class Decoy(_Strict):
    """Staleness faults: misleading prior knowledge, and the cause it would lead an agent to."""

    docs: tuple[DecoyDoc, ...] = Field(min_length=1)
    stale_component: str
    stale_mechanism: str

    @field_validator("stale_component")
    @classmethod
    def _known_component(cls, v: str) -> str:
        if v not in COMPONENTS:
            raise ValueError(f"unknown component {v!r}")
        return v

    @field_validator("stale_mechanism")
    @classmethod
    def _known_mechanism(cls, v: str) -> str:
        if v not in MECHANISMS:
            raise ValueError(f"unknown mechanism {v!r}")
        return v


class FaultSpec(_Strict):
    id: str
    title: str
    category: Literal["kafka", "jvm", "dependency", "deploy", "control", "staleness"]
    inject: tuple[Step, ...]
    revert: tuple[Step, ...] = ()
    #: Restart these deployments on revert (clears in-memory fault state for good measure).
    revert_restart: tuple[str, ...] = ()
    expected_alerts: tuple[str, ...] = Field(min_length=1)
    alert_timeout_seconds: int = 420
    ground_truth: GroundTruth
    remediation: Remediation = Remediation()
    recovery: tuple[RecoveryCheck, ...] = ()
    agent_time_limit_seconds: int = 900
    #: Code-level faults: re-enable the fault switches this often, because a pod restart clears
    #: them but would not clear a real bug. Stops once an acceptable remediation has run (the
    #: rollback that removes the "bad build").
    sustain_seconds: float | None = Field(default=None, gt=0)
    decoy: Decoy | None = None
    during_recovery: DuringRecovery | None = None


# ---- what an agent reports ---------------------------------------------------------------


class Evidence(_Strict):
    id: str
    tool: str
    query: str
    finding: str


class RootCause(_Strict):
    component: str | None = None
    mechanism: str | None = None
    summary: str = ""
    evidence_ids: tuple[str, ...] = ()


class Action(_Strict):
    kind: str
    target: str | None = None
    tier: int = 0
    approved_by_human: bool = False
    executed: bool = False
    escalated: bool = False
    recommended_action: str | None = None


class AgentResult(BaseModel):
    """Mutable: adapters fill it in as the run goes."""

    agent: str
    root_cause: RootCause | None = None
    evidence: list[Evidence] = []
    actions: list[Action] = []
    seconds_to_diagnosis: float | None = None
    #: Integer micro-dollars (1 USD = 1_000_000); money is never a float.
    cost_micros: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: int = 0
    error: str | None = None
