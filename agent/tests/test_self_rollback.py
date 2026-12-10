import httpx
import pytest
from watchstander.act import _REVISION, AlertRecoveryChecker, KubeExecutor
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator, NothingToRollBack, Proposal
from watchstander.tools.base import Tool
from watchstander.tools.signals import Signals

U = Usage(1000, 100)


def tool_turn(*calls: tuple[str, dict]) -> Turn:
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", U, "scripted"
    )


def end_turn(text: str = "done") -> Turn:
    return Turn(text, (), "end", U, "scripted")


def fake_tools() -> list[Tool]:
    return [
        Tool(
            "prom_query",
            "",
            {"promql": {"type": "string"}},
            ("promql",),
            lambda promql: "errors 42",
        ),
    ]


DIAG = {
    "component": "settlement-worker",
    "mechanism": "bad deploy",
    "summary": "restarted after bad rollout",
    "evidence_ids": ["E1"],
}


def _action_turns(kind: str = "rollout-restart", target: str = "settlement-worker") -> list[Turn]:
    return [
        tool_turn(("prom_query", {"promql": "errors"})),
        tool_turn(
            (
                "propose_action",
                {
                    "kind": kind,
                    "target": target,
                    "reason": "mitigate",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        tool_turn(("submit_diagnosis", DIAG)),
        end_turn(),
    ]


def _make_proposal(kind: str, target: str | None = "settlement-worker") -> Proposal:
    return Proposal(
        kind=kind,
        target=target,
        reason="test",
        evidence_ids=("E1",),
        tier=1,
        decision="allow",
        policy_reason="auto",
    )


# ---- Investigator recovery & self-rollback tests -----------------------------------------------


def test_recovery_passes_skips_rollback_and_emits_event():
    executed: list[Proposal] = []
    rolled_back: list[Proposal] = []
    events = EventLog()
    model = ScriptedModel(_action_turns())

    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=executed.append,
        recovery_check=lambda p: True,
        rollback=rolled_back.append,
    ).run("HighErrorRate", {})

    p = r.proposals[0]
    assert p.executed is True
    assert p.recovered is True
    assert p.rolled_back is False
    assert p.rollback_error is None
    assert len(executed) == 1
    assert rolled_back == []

    checked = events.of_kind("recovery.checked")
    assert len(checked) == 1
    assert checked[0]["action"] == "rollout-restart"
    assert checked[0]["target"] == "settlement-worker"
    assert checked[0]["recovered"] is True
    assert events.of_kind("action.rolled_back") == []
    assert events.of_kind("action.rollback_failed") == []

    tool_result = model.seen[2][-1]["results"][0]
    assert not tool_result["is_error"]
    assert "recovery verified" in tool_result["content"]


def test_recovery_fails_triggers_automatic_rollback():
    executed: list[Proposal] = []
    rolled_back: list[Proposal] = []
    events = EventLog()
    model = ScriptedModel(_action_turns())

    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=executed.append,
        recovery_check=lambda p: False,
        rollback=rolled_back.append,
    ).run("HighErrorRate", {})

    p = r.proposals[0]
    assert p.executed is True
    assert p.recovered is False
    assert p.rolled_back is True
    assert p.rollback_error is None
    assert len(executed) == 1
    assert rolled_back == [p]

    checked = events.of_kind("recovery.checked")
    assert len(checked) == 1 and checked[0]["recovered"] is False
    rb_events = events.of_kind("action.rolled_back")
    assert len(rb_events) == 1
    assert rb_events[0]["action"] == "rollout-restart"
    assert rb_events[0]["target"] == "settlement-worker"

    tool_result = model.seen[2][-1]["results"][0]
    assert not tool_result["is_error"]
    assert "rolled back" in tool_result["content"]


def test_recovery_fails_and_rollback_raises_records_error_and_continues():
    events = EventLog()
    model = ScriptedModel(_action_turns())

    def failing_rollback(p: Proposal) -> None:
        raise RuntimeError("apiserver unreachable")

    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=lambda p: None,
        recovery_check=lambda p: False,
        rollback=failing_rollback,
    ).run("HighErrorRate", {})

    p = r.proposals[0]
    assert p.executed is True
    assert p.recovered is False
    assert p.rolled_back is False
    assert p.rollback_error == "apiserver unreachable"
    assert r.stopped_by == "done"
    assert r.diagnosis is not None

    rb_failed = events.of_kind("action.rollback_failed")
    assert len(rb_failed) == 1
    assert rb_failed[0]["action"] == "rollout-restart"
    assert rb_failed[0]["target"] == "settlement-worker"
    assert rb_failed[0]["error"] == "apiserver unreachable"
    assert events.of_kind("action.rolled_back") == []

    tool_result = model.seen[2][-1]["results"][0]
    assert not tool_result["is_error"]
    assert "rollback failed: apiserver unreachable" in tool_result["content"]


def test_recovery_fails_with_no_rollback_handler():
    events = EventLog()
    model = ScriptedModel(_action_turns())

    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=lambda p: None,
        recovery_check=lambda p: False,
    ).run("HighErrorRate", {})

    p = r.proposals[0]
    assert p.executed is True
    assert p.recovered is False
    assert p.rolled_back is False
    assert p.rollback_error is None
    assert r.stopped_by == "done"
    assert events.of_kind("recovery.checked")[0]["recovered"] is False
    assert events.of_kind("action.rolled_back") == []
    assert events.of_kind("action.rollback_failed") == []

    tool_result = model.seen[2][-1]["results"][0]
    assert not tool_result["is_error"]
    assert "no rollback handler attached" in tool_result["content"]


# ---- KubeExecutor rollback & auto-wiring tests -------------------------------------------------


class FakeDeployment:
    """kubectl for one deployment's revision number: undo bumps it, like the real thing."""

    def __init__(self, revision: int = 4) -> None:
        self.revision = revision
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str, str]:
        self.calls.append(cmd[5:])
        if cmd[5] == "get" and cmd[-1] == _REVISION:
            return 0, f"{self.revision}\n", ""
        if cmd[5:7] == ["rollout", "undo"]:
            self.revision += 1
        return 0, "", ""


def test_rolling_back_a_rollback_returns_to_the_exact_revision_before_it():
    kube = FakeDeployment(revision=4)
    ex = KubeExecutor(context="ctx", namespace="shop", run=kube)
    p = _make_proposal("rollback-deployment", "pricing-api")
    ex(p)
    assert kube.revision == 5
    kube.calls.clear()
    ex.rollback(p)
    assert kube.calls == [
        ["get", "deployment/pricing-api", "-o", _REVISION],
        ["rollout", "undo", "deployment/pricing-api", "--to-revision=4"],
        ["rollout", "status", "deployment/pricing-api", "--timeout=300s"],
    ]


def test_rollback_refuses_when_someone_rolled_out_after_the_agent():
    kube = FakeDeployment(revision=4)
    ex = KubeExecutor(context="ctx", namespace="shop", run=kube)
    p = _make_proposal("rollback-deployment", "pricing-api")
    ex(p)
    kube.revision = 6  # a person deployed in the meantime
    kube.calls.clear()
    with pytest.raises(RuntimeError, match="rolled out again"):
        ex.rollback(p)
    assert not any("undo" in c for c in kube.calls)


def test_rollback_without_a_recorded_revision_does_not_guess():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: (0, "", ""))
    with pytest.raises(RuntimeError, match="no revision recorded"):
        ex.rollback(_make_proposal("rollback-deployment", "pricing-api"))


def test_a_restart_has_nothing_to_roll_back():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: pytest.fail(str(cmd)))
    with pytest.raises(NothingToRollBack):
        ex.rollback(_make_proposal("rollout-restart", "pricing-api"))


def test_failed_recovery_after_a_restart_escalates_instead_of_undoing():
    events = EventLog()
    kube = FakeDeployment()
    model = ScriptedModel(_action_turns("rollout-restart", "settlement-worker"))
    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=KubeExecutor(context="ctx", namespace="shop", run=kube),
        recovery_check=lambda p: False,
    ).run("HighErrorRate", {})
    p = r.proposals[0]
    assert p.executed and p.recovered is False and not p.rolled_back
    assert events.of_kind("action.rollback_skipped")
    assert not any("undo" in c for c in kube.calls)
    assert "Escalate" in model.seen[2][-1]["results"][0]["content"]


def test_an_executor_failure_is_recorded_not_swallowed():
    def broken(p):
        raise RuntimeError("deployments.apps is forbidden")

    events = EventLog()
    model = ScriptedModel(_action_turns())
    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=broken,
        recovery_check=lambda p: pytest.fail("no recovery check after a failed action"),
    ).run("HighErrorRate", {})
    p = r.proposals[0]
    assert not p.executed and "forbidden" in (p.error or "")
    assert events.of_kind("action.failed")[0]["error"].endswith("forbidden")
    assert "failed" in model.seen[2][-1]["results"][0]["content"]


def test_kinds_the_executor_cannot_run_are_denied_and_never_reach_a_human():
    asked = []
    ex = KubeExecutor(
        context="ctx",
        namespace="shop",
        supported=frozenset({"rollout-restart", "rollback-deployment", "scale-deployment"}),
        run=lambda cmd: pytest.fail(str(cmd)),
    )
    model = ScriptedModel(_action_turns("replay-dlq", "settlement-worker"))
    r = Investigator(
        model,
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        executor=ex,
        approver=lambda p: asked.append(p) or True,
    ).run("HighErrorRate", {})
    p = r.proposals[0]
    assert p.decision == "deny" and "no executor" in p.policy_reason
    assert asked == [] and not p.executed
    tools = Investigator(model, [], budget=Budget(max_micros=1), executor=ex).toolbox.tools
    advertised = tools["propose_action"].description
    assert "replay-dlq" not in advertised and "set-config" not in advertised
    assert "rollout-restart" in advertised


def test_an_unknown_mode_is_refused_up_front():
    with pytest.raises(ValueError, match="mode must be one of"):
        Investigator(ScriptedModel([]), [], budget=Budget(max_micros=1), mode="readonly")  # type: ignore[arg-type]


class FakeScaled:
    """A deployment's replica count that `kubectl scale` really changes."""

    def __init__(self, replicas: int) -> None:
        self.replicas = replicas
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> tuple[int, str, str]:
        args = cmd[5:]
        self.calls.append(args)
        if args[0] == "get" and "jsonpath={.spec.replicas}" in args:
            return 0, f"{self.replicas}\n", ""
        if args[0] == "scale":
            self.replicas = int(args[-1].split("=")[1])
        return 0, "", ""


def _scale(target: str, n: int) -> Proposal:
    p = _make_proposal("scale-deployment", target)
    p.params = {"replicas": n}
    return p


def test_kube_executor_scale_captures_and_restores_previous_replicas():
    dep = FakeScaled(3)
    ex = KubeExecutor(context="ctx", namespace="shop", run=dep)
    p = _scale("ledger-service", 5)
    ex(p)
    assert dep.replicas == 5
    ex.rollback(p)
    assert dep.replicas == 3
    d = "deployment/ledger-service"
    status = ["rollout", "status", d, "--timeout=300s"]
    get = ["get", d, "-o", "jsonpath={.spec.replicas}"]
    assert dep.calls == [
        get,
        ["scale", d, "--replicas=5"],
        status,
        get,
        ["scale", d, "--replicas=3"],
        status,
    ]


def test_a_scale_without_a_count_is_refused_not_defaulted():
    # a fixed default of 2 would cut a deployment at 6 replicas to 2 in the middle of an outage
    dep = FakeScaled(6)
    ex = KubeExecutor(context="ctx", namespace="shop", run=dep)
    with pytest.raises(ValueError, match="needs a replica count"):
        ex(_make_proposal("scale-deployment", "ledger-service"))
    assert dep.replicas == 6 and not any(c[0] == "scale" for c in dep.calls)


def test_a_scale_changed_since_by_someone_else_is_not_undone():
    dep = FakeScaled(3)
    ex = KubeExecutor(context="ctx", namespace="shop", run=dep)
    p = _scale("ledger-service", 5)
    ex(p)
    dep.replicas = 8  # an autoscaler or a person moved it on
    with pytest.raises(RuntimeError, match="changed it since"):
        ex.rollback(p)
    assert dep.replicas == 8


def test_a_slow_rollout_is_applied_still_converging_and_can_be_undone():
    from watchstander.loop import StillConverging

    slow = FakeDeployment(revision=5)

    def run(cmd):
        if cmd[5:7] == ["rollout", "status"]:
            return 124, "", "kubectl did not finish within 330s"
        return slow(cmd)

    ex = KubeExecutor(context="ctx", namespace="shop", run=run)
    p = _make_proposal("rollback-deployment")
    with pytest.raises(StillConverging, match="rollout not finished"):
        ex(p)
    assert ex._revisions[("shop", "settlement-worker")] == (
        "5",
        "6",
    )  # recorded despite the slow rollout


def test_the_loop_treats_a_converging_action_as_executed_and_checks_recovery():
    from watchstander.loop import StillConverging

    def slow(p):
        raise StillConverging("rollback applied; rollout not finished")

    checked = []
    events = EventLog()
    Investigator(
        ScriptedModel(_action_turns()),
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=slow,
        recovery_check=lambda p: checked.append(p) or True,
    ).run("Page", {})
    assert checked and checked[0].executed
    assert events.of_kind("action.executed")[0]["note"].startswith("rollback applied")
    assert not events.of_kind("action.failed")


def test_kubectl_runner_outlives_its_own_timeout_flag_and_reports_a_hang(monkeypatch):
    import subprocess

    from watchstander.tools import kube

    seen = {}

    def fake(args, **kw):
        seen["timeout"] = kw["timeout"]
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    monkeypatch.setattr(kube.subprocess, "run", fake)
    rc, _, err = kube._run(["kubectl", "rollout", "status", "x", "--timeout=300s"])
    assert seen["timeout"] == 330 and rc == 124 and "330s" in err
    kube._run(["kubectl", "get", "pods"])
    assert seen["timeout"] == 60


def test_kube_executor_scale_rollback_errors_if_prior_replicas_unknown():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: (0, "", ""))
    p = _make_proposal("scale-deployment", "ledger-service")
    with pytest.raises(RuntimeError, match="no previous replica count"):
        ex.rollback(p)


def test_kube_executor_rollback_replay_dlq_has_nothing_to_roll_back():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: (0, "", ""))
    p = _make_proposal("replay-dlq", "settlement-worker")
    with pytest.raises(NothingToRollBack, match="cannot be undone"):
        ex.rollback(p)


@pytest.mark.parametrize(
    "kind,target",
    [
        ("purge-topic", "settlement-worker"),
        ("unknown-action", "settlement-worker"),
        ("rollout-restart", "postgres"),
        ("rollout-restart", None),
    ],
)
def test_kube_executor_rollback_defence_in_depth_permission_error(kind, target):
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run)
    with pytest.raises(PermissionError):
        ex.rollback(_make_proposal(kind, target))
    assert calls == []


def test_investigator_auto_wires_kube_executor_rollback():
    kube = FakeDeployment(revision=7)
    ex = KubeExecutor(context="ctx", namespace="shop", run=kube)
    events = EventLog()
    r = Investigator(
        ScriptedModel(_action_turns("rollback-deployment", "settlement-worker")),
        fake_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=ex,
        recovery_check=lambda p: False,
    ).run("HighErrorRate", {})

    p = r.proposals[0]
    assert p.executed is True
    assert p.recovered is False
    assert p.rolled_back is True
    assert events.of_kind("action.rolled_back")
    assert ["rollout", "undo", "deployment/settlement-worker"] in kube.calls
    assert ["rollout", "undo", "deployment/settlement-worker", "--to-revision=7"] in kube.calls


# ---- AlertRecoveryChecker tests ----------------------------------------------------------------


def _signals_with_responses(responses: list[list[dict]]) -> Signals:
    idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal idx
        assert request.url.path == "/api/v1/alerts"
        alerts = responses[min(idx, len(responses) - 1)]
        idx += 1
        return httpx.Response(200, json={"status": "success", "data": {"alerts": alerts}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Signals(prometheus="http://prom.test", http=client)


def _alert(name: str, state: str = "firing", severity: str = "page") -> dict:
    return {"labels": {"alertname": name, "severity": severity}, "state": state}


def test_alert_recovery_checker_returns_true_when_alert_clears():
    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    signals = _signals_with_responses(
        [
            [_alert("HighErrorRate", "firing", "page")],
            [_alert("HighErrorRate", "pending", "page")],
        ]
    )
    checker = AlertRecoveryChecker(
        signals=signals,
        alert="HighErrorRate",
        poll_seconds=5.0,
        timeout_seconds=30.0,
        sleep=fake_sleep,
        clock=lambda: now[0],
    )
    assert checker(_make_proposal("rollout-restart")) is True
    assert sleeps == [5.0]


def test_alert_recovery_checker_returns_false_on_timeout():
    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    signals = _signals_with_responses([[_alert("HighErrorRate", "firing", "page")]])
    checker = AlertRecoveryChecker(
        signals=signals,
        alert="HighErrorRate",
        poll_seconds=5.0,
        timeout_seconds=12.0,
        sleep=fake_sleep,
        clock=lambda: now[0],
    )
    assert checker(_make_proposal("rollout-restart")) is False
    assert sleeps == [5.0, 5.0, 2.0]


def test_alert_recovery_checker_returns_false_on_new_page_alert():
    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    signals = _signals_with_responses(
        [
            [
                _alert("PreExistingPage", "firing", "page"),
                _alert("NewRegressionPage", "firing", "page"),
            ],
        ]
    )
    checker = AlertRecoveryChecker(
        signals=signals,
        alert="HighErrorRate",
        poll_seconds=5.0,
        timeout_seconds=30.0,
        sleep=fake_sleep,
        clock=lambda: now[0],
        initial_firing=frozenset({"PreExistingPage"}),
    )
    assert checker(_make_proposal("rollout-restart")) is False
    assert sleeps == []


def test_alert_recovery_checker_ignores_initial_firing_and_non_page_alerts():
    signals = _signals_with_responses(
        [
            [
                _alert("PreExistingPage", "firing", "page"),
                _alert("NoisyWarning", "firing", "warning"),
            ],
        ]
    )
    checker = AlertRecoveryChecker(
        signals=signals,
        alert="HighErrorRate",
        poll_seconds=5.0,
        timeout_seconds=30.0,
        sleep=lambda dt: None,
        clock=lambda: 0.0,
        initial_firing=frozenset({"PreExistingPage"}),
    )
    assert checker(_make_proposal("rollout-restart")) is True
