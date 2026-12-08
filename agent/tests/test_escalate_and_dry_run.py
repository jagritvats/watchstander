"""Milestone 1: escalate (tier 0), server-side dry run, and the richer approval page."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from watchstander.act import KubeExecutor
from watchstander.api import Service, create_app
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator, Proposal
from watchstander.policy import decide
from watchstander.rules import ActionHistory, Policy
from watchstander.scope import DEFAULT_SCOPE, ScopeError, parse_scope
from watchstander.tools.base import Tool

U = Usage(100, 50)


def _turn(*calls: tuple[str, dict]) -> Turn:
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", U, "s"
    )


def _tools() -> list[Tool]:
    return [
        Tool(
            "prom_query",
            "",
            {"promql": {"type": "string"}},
            ("promql",),
            lambda promql: "order_errors_total 99",
        )
    ]


def _wait_for(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---- escalate (tier 0) -------------------------------------------------------------------


def test_escalate_is_allowed_for_out_of_scope_targets_and_read_only_mode():
    narrow = parse_scope({"mode": "read-only", "targets": [{"name": "pricing-api"}]})
    for mode in ("read-only", "approve-all", "auto-tier1"):
        v = decide(
            "escalate", "postgres", mode, executable=frozenset({"rollout-restart"}), scope=narrow
        )
        assert v.decision == "allow" and v.tier == 0
    assert decide("escalate", "postgres", "typo", scope=narrow).decision == "deny"  # type: ignore[arg-type]


def test_escalate_cannot_be_restricted_in_scope_or_blocked_by_rules():
    with pytest.raises(ScopeError, match="tier-0"):
        parse_scope({"kinds": {"escalate": {"enabled": False}}})
    scope = parse_scope(
        {
            "mode": "auto-tier1",
            "policy": {
                "limits": {"max_actions_per_incident": 1, "cooldown_seconds": 600},
                "freeze": [{"reason": "always frozen"}],
            },
        }
    )
    history = ActionHistory(clock=lambda: 1000.0)
    history.finish("inc-1", "rollout-restart", "postgres", executed=True)
    pol = Policy.from_scope(scope, clock=lambda: 1010.0)
    v = pol.decide("escalate", "postgres", "auto-tier1", incident="inc-1", history=history)
    assert v.decision == "allow" and v.tier == 0


def test_escalate_records_proposal_emits_event_and_never_mutates_cluster():
    executed: list[Proposal] = []
    events = EventLog()
    scope = parse_scope({"mode": "read-only", "targets": [{"name": "pricing-api"}]})
    model = ScriptedModel(
        [
            _turn(("prom_query", {"promql": "up"})),
            _turn(
                (
                    "propose_action",
                    {
                        "kind": "escalate",
                        "target": "postgres",
                        "reason": "postgres is outside agent scope",
                        "recommended_action": "Fail over primary postgres instance",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            _turn(
                (
                    "submit_diagnosis",
                    {
                        "component": "postgres",
                        "mechanism": "disk full",
                        "summary": "pg disk full",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            Turn("done", (), "end", U, "s"),
        ]
    )
    inv = Investigator(
        model,
        _tools(),
        budget=Budget(max_micros=10**9),
        mode="read-only",
        events=events,
        executor=executed.append,
        scope=scope,
    )
    assert "escalate" in inv.toolbox.tools["propose_action"].description
    r = inv.run("OrderApiErrors", {})
    assert executed == []
    assert len(r.proposals) == 1
    p = r.proposals[0]
    assert p.kind == "escalate" and p.tier == 0 and p.escalated is True and p.executed is False
    assert p.params["recommended_action"] == "Fail over primary postgres instance"
    esc = events.of_kind("action.escalated")
    assert len(esc) == 1 and esc[0]["target"] == "postgres"
    assert "escalated to a human" in model.seen[2][-1]["results"][0]["content"]


def test_legacy_spec_stays_unchanged_for_replay_compatibility():
    inv = Investigator(ScriptedModel([]), [], budget=Budget(max_micros=1), scope=DEFAULT_SCOPE)
    spec = inv.toolbox.tools["propose_action"]
    assert "escalate" not in spec.description
    assert set(spec.params) == {"kind", "target", "reason", "evidence_ids"}


# ---- server-side dry run -----------------------------------------------------------------


BEFORE_YAML = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: settlement-worker
  resourceVersion: "101"
  managedFields:
    - manager: kubectl
spec:
  replicas: 1
status:
  availableReplicas: 1
"""

AFTER_YAML = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: settlement-worker
  resourceVersion: "102"
  managedFields:
    - manager: kubectl-scale
spec:
  replicas: 3
status:
  availableReplicas: 1
"""


def test_kube_executor_dry_run_strips_volatile_fields_and_diffs():
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd:
            return 0, BEFORE_YAML, ""
        if "--dry-run=server" in cmd:
            return 0, AFTER_YAML, ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run)
    p = Proposal(
        "scale-deployment",
        "settlement-worker",
        "lag",
        ("E1",),
        2,
        "needs-approval",
        "tier 2",
        params={"replicas": 3},
    )
    res = ex.dry_run(p)
    assert "scale deployment/settlement-worker --replicas=3" in res.command
    assert "-  replicas: 1" in res.diff
    assert "+  replicas: 3" in res.diff
    assert "resourceVersion" not in res.diff
    assert "managedFields" not in res.diff
    assert "availableReplicas" not in res.diff
    assert any("--dry-run=server" in c and "-o" in c and "yaml" in c for c in calls)


def test_dry_run_failure_blocks_approval_and_execution():
    asked: list[Proposal] = []
    executed: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        if "--dry-run=server" in cmd:
            return 1, "", "admission webhook denied the request"
        if "get" in cmd:
            return 0, BEFORE_YAML, ""
        executed.append(cmd)
        return 0, "", ""

    scope = parse_scope({"mode": "approve-all", "dry_run_first": True})
    events = EventLog()
    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run, scope=scope)
    model = ScriptedModel(
        [
            _turn(("prom_query", {"promql": "lag"})),
            _turn(
                (
                    "propose_action",
                    {
                        "kind": "scale-deployment",
                        "target": "settlement-worker",
                        "replicas": 3,
                        "reason": "lag",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            Turn("done", (), "end", U, "s"),
        ]
    )
    r = Investigator(
        model,
        _tools(),
        budget=Budget(max_micros=10**9),
        mode="approve-all",
        events=events,
        executor=ex,
        approver=lambda p: asked.append(p) or True,
        scope=scope,
    ).run("SettlementLagGrowing", {})
    assert asked == [] and executed == []
    assert r.proposals[0].executed is False
    assert "admission webhook denied" in (r.proposals[0].error or "")
    dry_ev = events.of_kind("action.dry_run")
    assert len(dry_ev) == 1 and dry_ev[0]["ok"] is False
    assert events.of_kind("action.failed")


# ---- richer approval page ----------------------------------------------------------------


def test_approval_page_and_api_show_diagnosis_evidence_command_and_dry_run_diff():
    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        if "get" in cmd and "-o" in cmd and "yaml" in cmd:
            return 0, BEFORE_YAML, ""
        if "--dry-run=server" in cmd:
            return 0, AFTER_YAML, ""
        if "get" in cmd and "jsonpath={.spec.replicas}" in cmd:
            return 0, "1\n", ""
        return 0, "", ""

    scope = parse_scope({"mode": "approve-all", "dry_run_first": True})

    def factory(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "order_errors"})),
                _turn(
                    (
                        "submit_diagnosis",
                        {
                            "component": "settlement-worker",
                            "mechanism": "consumer stall",
                            "summary": "worker lagging behind orders topic",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                _turn(
                    (
                        "propose_action",
                        {
                            "kind": "scale-deployment",
                            "target": "settlement-worker",
                            "replicas": 3,
                            "reason": "add consumer throughput",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                Turn("done", (), "end", U, "s"),
            ]
        )
        return Investigator(
            model,
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="approve-all",
            events=events,
            executor=KubeExecutor(context="ctx", namespace="shop", run=fake_run, scope=scope),
            approver=approver,
            scope=scope,
        )

    svc = Service(factory, approval_timeout_s=5.0)
    client = TestClient(create_app(svc))
    client.post(
        "/alerts",
        json={"alerts": [{"status": "firing", "labels": {"alertname": "Lag", "severity": "page"}}]},
    )
    assert _wait_for(lambda: svc.approvals)
    aid = next(iter(svc.approvals))

    # HTML approval page contains diagnosis, cited evidence, params, command, and dry-run diff
    page = client.get("/").text
    assert "consumer stall" in page
    assert "order_errors_total 99" in page
    assert "replicas=3" in page
    assert "scale deployment/settlement-worker --replicas=3" in page
    assert "+  replicas: 3" in page

    # JSON approval detail endpoint matches
    detail = client.get(f"/approvals/{aid}").json()
    assert detail["diagnosis"]["component"] == "settlement-worker"
    assert detail["cited_evidence"][0]["id"] == "E1"
    assert "+  replicas: 3" in detail["proposal"]["dry_run_diff"]

    # Approve and verify completion + dry_run ledger entry
    assert client.post(f"/approvals/{aid}", json={"approve": True}).json()["approved"] is True
    assert _wait_for(lambda: svc.incidents["inc-1"].status == "closed")
    assert any(e["kind"] == "action.dry_run" for e in svc.incidents["inc-1"].events.events)
    assert any(e.tool == "dry_run" for e in svc.incidents["inc-1"].result.ledger.entries.values())
