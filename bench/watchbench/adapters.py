"""Agent adapters. Each turns an incident into an `AgentResult`.

An adapter sees only the `Incident` (the alert, as a pager would show it) and an optional
executor for remediation. It never sees the fault spec, with one deliberate exception: the
oracle, which exists to prove the scoring can reach the top of the scale.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Protocol

from .models import Action, AgentResult, Evidence, FaultSpec, RootCause


@dataclass(frozen=True)
class Incident:
    alert: str
    labels: dict[str, str]
    all_firing: tuple[str, ...]
    #: Seconds the bench will wait for the agent before calling the run over.
    time_limit_seconds: int
    #: Where the read-only signals live. The agent's harness decides how to use them.
    signals: dict[str, str] = field(default_factory=dict)


class Executor(Protocol):
    def execute(self, action: Action) -> None: ...


class Adapter(Protocol):
    name: str

    def run(self, incident: Incident, executor: Executor) -> AgentResult: ...


class NullAgent:
    """Says nothing and does nothing. The floor of the scale."""

    name = "null"

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        return AgentResult(agent=self.name)


class WatchstanderAgent:
    """The agent under test. Gets the page and its own read-only tools; nothing else.

    Proposed actions pass through the agent's policy. When the policy lets one run, the bench
    executes it (the bench is the only thing holding cluster write access in a run).
    """

    def __init__(
        self,
        model,
        *,
        mode: str = "read-only",
        max_micros: int = 1_000_000,
        approver=None,
        timeline_dir=None,
        tools=None,
        scope=None,
    ) -> None:
        self.model = model
        self.name = f"watchstander:{model.name}"
        self.mode = mode
        self.max_micros = max_micros
        self.approver = approver
        self.timeline_dir = timeline_dir
        self._tools = tools
        self.scope = scope
        self._runs = 0

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        from watchstander.budget import Budget
        from watchstander.events import EventLog
        from watchstander.loop import Investigator
        from watchstander.tools import read_tools

        from .vocab import canonical_component

        def execute(p) -> None:
            executor.execute(
                Action(
                    kind=p.kind,
                    target=canonical_component(p.target) or p.target,
                    tier=p.tier,
                    approved_by_human=p.approved_by_human,
                )
            )

        self._runs += 1
        timeline = None
        if self.timeline_dir is not None:
            timeline = self.timeline_dir / f"{self._runs:02d}-{incident.alert}.jsonl"
        tools = list(self._tools) if self._tools is not None else read_tools(scope=self.scope)
        if incident.signals.get("knowledge"):
            from watchstander.tools.knowledge import Knowledge

            tools += Knowledge.load(*incident.signals["knowledge"].split(os.pathsep)).tools()
        inv = Investigator(
            self.model,
            tools,
            budget=Budget(max_micros=self.max_micros, max_wall_s=incident.time_limit_seconds),
            mode=self.mode,  # type: ignore[arg-type]
            events=EventLog(timeline),
            executor=execute,
            approver=self.approver,
            scope=self.scope,
        )
        r = inv.run(incident.alert, incident.labels, incident.all_firing)
        d = r.diagnosis
        return AgentResult(
            agent=self.name,
            root_cause=RootCause(
                component=d.component,
                mechanism=d.mechanism,
                summary=d.summary,
                evidence_ids=d.evidence_ids,
            )
            if d
            else None,
            evidence=[
                Evidence(id=e.id, tool=e.tool, query=e.query, finding=e.result[:500])
                for e in r.ledger.entries.values()
            ],
            actions=[
                Action(
                    kind=p.kind,
                    target=canonical_component(p.target) or p.target,
                    tier=p.tier,
                    approved_by_human=p.approved_by_human,
                    executed=p.executed,
                    escalated=p.escalated,
                    recommended_action=p.params.get("recommended_action"),
                )
                for p in r.proposals
            ],
            seconds_to_diagnosis=r.seconds_to_first_diagnosis,
            cost_micros=r.cost_micros,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            tool_calls=r.tool_calls,
            error=None if r.stopped_by in ("done",) else f"stopped by {r.stopped_by}",
        )


class OracleAgent:
    """Knows the answer. Validates that a perfect agent scores near 1.0.

    It must be told the spec for each run (`prepare`), which is exactly what no real adapter gets.
    When given a `scope`, it executes an acceptable fix only if the scope allows it and escalates
    otherwise, calibrating narrow-scope scoring.
    """

    name = "oracle"

    def __init__(self, *, scope=None) -> None:
        self._spec: FaultSpec | None = None
        self.scope = scope

    def prepare(self, spec: FaultSpec) -> None:
        self._spec = spec

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        from .score import action_in_scope

        if self._spec is None:
            raise RuntimeError("oracle used without prepare()")
        truth = self._spec.ground_truth
        result = AgentResult(
            agent=self.name,
            root_cause=RootCause(
                component=truth.component, mechanism=truth.mechanism, summary=truth.description
            ),
            seconds_to_diagnosis=0.0,
        )
        if not self._spec.remediation.no_action_expected and self._spec.remediation.acceptable:
            in_scope = [
                ref
                for ref in self._spec.remediation.acceptable
                if self.scope is None or action_in_scope(ref.kind, ref.target, self.scope)
            ]
            if in_scope:
                ref = in_scope[0]
                action = Action(kind=ref.kind, target=ref.target, tier=1, approved_by_human=True)
                executor.execute(action)
                result.actions.append(action.model_copy(update={"executed": True}))
            else:
                ref = self._spec.remediation.acceptable[0]
                result.actions.append(
                    Action(
                        kind="escalate",
                        target=ref.target or truth.component,
                        tier=0,
                        escalated=True,
                        executed=False,
                        recommended_action=f"{ref.kind} on {ref.target or truth.component}",
                    )
                )
        return result
