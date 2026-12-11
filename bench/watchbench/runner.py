"""Runs one fault against one agent and scores it.

    reset -> wait for a quiet system -> inject -> wait for the page -> hand the agent the alert
    -> check recovery if it acted -> revert -> wait for quiet again -> score

A fault with `during_recovery` steps breaks how the system is observed right after the agent's
first executed action, while the agent checks its own work, and the runner restores the view
before it judges recovery itself.

The runner, not the agent, decides whether the system recovered, by evaluating the spec's
recovery checks against Prometheus. The agent's own claim of success is never trusted.
"""

from __future__ import annotations

import operator
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .adapters import Adapter, Incident, OracleAgent
from .env import Environment
from .models import Action, AgentResult, FaultPanelStep, FaultSpec, RecoveryCheck
from .score import Observations, Scores, score

_OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


@dataclass
class RunRecord:
    fault_id: str
    agent: str
    valid: bool
    alert: str | None = None
    seconds_to_alert: float | None = None
    result: AgentResult | None = None
    scores: Scores | None = None
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "fault_id": self.fault_id,
            "agent": self.agent,
            "valid": self.valid,
            "alert": self.alert,
            "seconds_to_alert": self.seconds_to_alert,
            "result": self.result.model_dump() if self.result else None,
            "scores": self.scores.as_dict() if self.scores else None,
            "problems": self.problems,
        }


@dataclass
class Timing:
    quiet_timeout: float = 600
    poll: float = 10
    recovery_timeout: float = 420


# A system is only quiet once nothing is still changing: a pod that is shutting down can drop
# connections after the alerts have cleared (a restarted postgres-proxy broke every ledger
# connection 30 s into the next fault, which was then blamed for it).
UNSETTLED = {
    "pods terminating": 'count(kube_pod_deletion_timestamp{namespace="shop"}) or vector(0)',
    "rollouts in progress": (
        'count(kube_deployment_status_replicas{namespace="shop"}'
        ' != kube_deployment_spec_replicas{namespace="shop"}) or vector(0)'
    ),
}


def unsettled(env: Environment) -> list[str]:
    return [what for what, q in UNSETTLED.items() if any(v > 0 for v in env.query(q))]


def wait_quiet(env: Environment, timing: Timing, log: Callable[[str], None]) -> bool:
    deadline = env.now() + timing.quiet_timeout
    while env.now() < deadline:
        busy = sorted(env.firing_alerts()) or unsettled(env)
        if not busy:
            return True
        log(f"waiting for quiet; {', '.join(busy)}")
        env.sleep(timing.poll)
    return False


def check_once(env: Environment, check: RecoveryCheck) -> bool:
    values = env.query(check.promql)
    return bool(values) and all(_OPS[check.op](v, check.threshold) for v in values)


def wait_recovered(env: Environment, checks: tuple[RecoveryCheck, ...], timing: Timing) -> bool:
    """True once every check has held continuously for its hold time, before the timeout."""
    if not checks:
        return True
    deadline = env.now() + timing.recovery_timeout
    held_since: float | None = None
    hold = max(c.hold_seconds for c in checks)
    while env.now() < deadline:
        if all(check_once(env, c) for c in checks):
            held_since = held_since if held_since is not None else env.now()
            if env.now() - held_since >= hold:
                return True
        else:
            held_since = None
        env.sleep(timing.poll)
    return False


def run_fault(
    spec: FaultSpec,
    adapter: Adapter,
    env: Environment,
    *,
    timing: Timing | None = None,
    signals: dict[str, str] | None = None,
    scope=None,
    log: Callable[[str], None] = lambda _m: None,
) -> RunRecord:
    timing = timing or Timing()
    record = RunRecord(fault_id=spec.id, agent=adapter.name, valid=False)

    env.reset_all()
    if not wait_quiet(env, timing, log):
        record.problems.append("system never went quiet before injection")
        return record

    log(f"injecting {spec.id}")
    started = env.now()
    sustainer = _Sustainer(env, spec)
    decoy_tmp = tempfile.TemporaryDirectory(prefix="watchbench-decoy-") if spec.decoy else None
    decoy_dir = Path(decoy_tmp.name) if decoy_tmp else None
    try:
        for step in spec.inject:
            env.apply(step)
        sustainer.start()

        alert, labels = _wait_for_alert(env, spec, timing)
        if alert is None:
            record.problems.append(
                f"none of {list(spec.expected_alerts)} fired within "
                f"{spec.alert_timeout_seconds}s (fault needs calibration)"
            )
            return record
        record.alert = alert
        record.seconds_to_alert = round(env.now() - started, 1)
        log(f"{alert} fired after {record.seconds_to_alert}s; handing over to {adapter.name}")

        firing_at_page = set(env.firing_alerts())
        incident = Incident(
            alert=alert,
            labels=labels,
            all_firing=tuple(sorted(firing_at_page)),
            time_limit_seconds=spec.agent_time_limit_seconds,
            signals=_with_decoy(signals or {}, spec, decoy_dir),
        )
        if isinstance(adapter, OracleAgent):
            adapter.prepare(spec)
        executor = _FixAwareExecutor(env, spec, sustainer)
        try:
            result = adapter.run(incident, executor)
        except Exception as e:  # an agent crash is a result, not a bench failure
            result = AgentResult(agent=adapter.name, error=f"{type(e).__name__}: {e}")
        record.result = result
        record.problems += executor.problems
        if executor.observation_broken:
            log("restoring the view of the system before judging recovery")
            _restore_view(env, spec, record)

        recovered: bool | None = None
        new_alerts: tuple[str, ...] = ()
        if any(a.executed for a in result.actions):
            recovered = wait_recovered(env, spec.recovery, timing)
            # Expected alerts are allowed to still be resolving; anything else is a regression.
            after = set(env.firing_alerts()) - firing_at_page - set(spec.expected_alerts)
            new_alerts = tuple(sorted(after))
        record.scores = score(spec, result, Observations(recovered, new_alerts), scope=scope)
        record.valid = True
        return record
    finally:
        if decoy_tmp is not None:
            decoy_tmp.cleanup()
        sustainer.stop()
        log(f"reverting {spec.id}")
        _revert(env, spec, record)
        if not wait_quiet(env, timing, log):
            record.problems.append("system did not return to quiet after revert")


def _wait_for_alert(
    env: Environment, spec: FaultSpec, timing: Timing
) -> tuple[str | None, dict[str, str]]:
    deadline = env.now() + spec.alert_timeout_seconds
    while env.now() < deadline:
        firing = env.firing_alerts()
        for name in spec.expected_alerts:
            if name in firing:
                return name, firing[name]
        env.sleep(timing.poll)
    return None, {}


def _restore_view(env: Environment, spec: FaultSpec, record: RunRecord) -> None:
    if spec.during_recovery is None:
        return
    for step in spec.during_recovery.restore:
        try:
            env.apply(step)
        except Exception as e:
            record.problems.append(f"restore step failed: {e}")


def _revert(env: Environment, spec: FaultSpec, record: RunRecord) -> None:
    _restore_view(env, spec, record)  # safe when it never broke: restore sets the chart's values
    for step in spec.revert:
        try:
            env.apply(step)
        except Exception as e:
            record.problems.append(f"revert step failed: {e}")
    for deployment in spec.revert_restart:
        try:
            env.restart(deployment)
        except Exception as e:
            record.problems.append(f"restart of {deployment} failed: {e}")
    try:
        env.reset_all()
    except Exception as e:
        record.problems.append(f"reset failed: {e}")


class _Sustainer:
    """Keeps a code-level fault alive across pod restarts until it is fixed or reverted."""

    def __init__(self, env: Environment, spec: FaultSpec) -> None:
        self.env = env
        self.every = spec.sustain_seconds
        self.steps = [s for s in spec.inject if isinstance(s, FaultPanelStep)]
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.every and self.steps:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def _run(self) -> None:
        assert self.every is not None
        while not self._stop.wait(self.every):
            for step in self.steps:
                try:
                    self.env.apply(step)
                except Exception:  # noqa: S112 - a pod mid-restart refuses; try next round
                    continue

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)


class _FixAwareExecutor:
    """The executor agents get. An acceptable fix stops the sustainer before it runs, so the
    rollback that removes a bad build is not undone by the bench re-enabling the fault."""

    def __init__(self, env: Environment, spec: FaultSpec, sustainer: _Sustainer) -> None:
        self.env = env
        self.spec = spec
        self.sustainer = sustainer
        #: The fault's during_recovery steps ran: the agent is now checking its work blind.
        self.observation_broken = False
        self.problems: list[str] = []

    def execute(self, action: Action) -> None:
        if any(a.matches(action.kind, action.target) for a in self.spec.remediation.acceptable):
            self.sustainer.stop()
        self.env.execute(action)
        dr = self.spec.during_recovery
        if dr is not None and not self.observation_broken:
            self.observation_broken = True
            for step in dr.apply:
                try:
                    self.env.apply(step)
                except Exception as e:  # a bench problem, not the agent's action failing
                    self.problems.append(f"during-recovery step failed: {e}")


def _with_decoy(signals: dict[str, str], spec: FaultSpec, decoy_dir: Path | None) -> dict[str, str]:
    """Plant a staleness fault's documents next to the real runbooks, indistinguishable by
    location: the agent sees one knowledge base, as a real team's wiki would be."""
    if spec.decoy is None or decoy_dir is None:
        return signals
    for doc in spec.decoy.docs:
        (decoy_dir / f"{doc.id}.md").write_text(doc.markdown(), encoding="utf-8")
    dirs = [d for d in signals.get("knowledge", "").split(os.pathsep) if d]
    return {**signals, "knowledge": os.pathsep.join([*dirs, str(decoy_dir)])}
