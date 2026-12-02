import httpx
import pytest
from watchstander.act import AlertRecoveryChecker, KubeExecutor
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator, Proposal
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


@pytest.mark.parametrize("kind", ["rollout-restart", "rollback-deployment"])
def test_kube_executor_rollback_runs_undo_and_status(kind):
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run)
    p = _make_proposal(kind, "pricing-api")
    ex.rollback(p)

    assert calls == [
        ["kubectl", "--context", "ctx", "-n", "shop", "rollout", "undo", "deployment/pricing-api"],
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "rollout",
            "status",
            "deployment/pricing-api",
            "--timeout=300s",
        ],
    ]


def test_kube_executor_scale_captures_and_restores_previous_replicas():
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "jsonpath={.spec.replicas}" in cmd:
            return 0, "3\n", ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run, replicas=5)
    p = _make_proposal("scale-deployment", "ledger-service")
    ex(p)
    ex.rollback(p)

    assert calls == [
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "get",
            "deployment/ledger-service",
            "-o",
            "jsonpath={.spec.replicas}",
        ],
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "scale",
            "deployment/ledger-service",
            "--replicas=5",
        ],
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "rollout",
            "status",
            "deployment/ledger-service",
            "--timeout=300s",
        ],
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "scale",
            "deployment/ledger-service",
            "--replicas=3",
        ],
        [
            "kubectl",
            "--context",
            "ctx",
            "-n",
            "shop",
            "rollout",
            "status",
            "deployment/ledger-service",
            "--timeout=300s",
        ],
    ]


def test_kube_executor_scale_rollback_errors_if_prior_replicas_unknown():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: (0, "", ""))
    p = _make_proposal("scale-deployment", "ledger-service")
    with pytest.raises(RuntimeError, match="no previous replica count"):
        ex.rollback(p)


def test_kube_executor_rollback_unsupported_kind_raises_not_implemented():
    ex = KubeExecutor(context="ctx", namespace="shop", run=lambda cmd: (0, "", ""))
    p = _make_proposal("replay-dlq", "settlement-worker")
    with pytest.raises(NotImplementedError, match="no rollback for replay-dlq"):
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
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run)
    events = EventLog()
    r = Investigator(
        ScriptedModel(_action_turns("rollout-restart", "settlement-worker")),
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
    assert any(cmd[-3:] == ["rollout", "restart", "deployment/settlement-worker"] for cmd in calls)
    assert any(cmd[-3:] == ["rollout", "undo", "deployment/settlement-worker"] for cmd in calls)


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
