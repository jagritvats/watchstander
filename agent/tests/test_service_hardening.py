"""Milestone 3: startup RBAC self-check, SQLite persistence, notifications, post-incident drafts."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from watchstander.act import RbacMismatchError, check_rbac
from watchstander.api import Incident, Service, create_app
from watchstander.budget import Budget
from watchstander.cli import build_service
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.notify import Notifier
from watchstander.rules import ActionHistory, Policy
from watchstander.scope import parse_scope
from watchstander.store import StateStore
from watchstander.tools.base import Tool
from watchstander.tools.signals import Signals
from watchstander.writeup import workload_image_tags

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "watchstander"
U = Usage(100, 50)


def _turn(*calls: tuple[str, dict]) -> Turn:
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", U, "s"
    )


def _tools() -> list[Tool]:
    return [
        Tool("prom_query", "", {"promql": {"type": "string"}}, ("promql",), lambda promql: "ok")
    ]


def _wait_for(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _signals() -> Signals:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "success", "data": {"alerts": []}})

    return Signals(
        prometheus="http://prom.test", http=httpx.Client(transport=httpx.MockTransport(handler))
    )


# ---- startup RBAC self-check -------------------------------------------------------------


def test_rbac_self_check_refuses_or_degrades_on_mismatch():
    scope = parse_scope(
        {
            "mode": "auto-tier1",
            "rbac_check_on_startup": True,
            "targets": [
                {"name": "ledger-service"},
                {"name": "postgres-proxy"},
                {"name": "readonly-svc", "mode": "read-only"},
            ],
            "read": {"knowledge": []},
        }
    )

    def missing_pg_proxy(cmd: list[str]) -> tuple[int, str, str]:
        if "deployments/postgres-proxy" in cmd:
            return 1, "no\n", ""
        return 0, "yes\n", ""

    gaps = check_rbac(scope, context="ctx", run=missing_pg_proxy)
    assert len(gaps) == 1 and gaps[0].target == "postgres-proxy"

    with pytest.raises(RbacMismatchError, match="postgres-proxy"):
        build_service(
            ScriptedModel([]),
            scope=scope,
            approval_token="t",
            signals=_signals(),
            rbac_runner=missing_pg_proxy,
        )

    degrading = scope.model_copy(update={"on_rbac_mismatch": "read-only"})
    svc = build_service(
        ScriptedModel([]),
        scope=degrading,
        approval_token="t",
        signals=_signals(),
        rbac_runner=missing_pg_proxy,
    )
    inc = Incident("inc-1", "OrderApiErrors", {}, EventLog())
    inv = svc.factory(inc.events, lambda p: True, inc)
    assert inv.mode == "read-only" and inv.executor is None
    assert inc.events.of_kind("rbac.degraded")


# ---- SQLite persistence ------------------------------------------------------------------


def test_sqlite_persistence_survives_restart_for_incidents_approvals_and_cooldowns(tmp_path):
    db = tmp_path / "state.sqlite"
    store1 = StateStore(db)
    scope = parse_scope(
        {
            "mode": "approve-all",
            "policy": {"limits": {"cooldown_seconds": 600}},
            "read": {"knowledge": []},
        }
    )
    history1 = ActionHistory(clock=lambda: 1000.0, store=store1)

    def factory1(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "x"})),
                _turn(
                    (
                        "submit_diagnosis",
                        {
                            "component": "pricing-api",
                            "mechanism": "bad deploy",
                            "summary": "restarted",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                _turn(
                    (
                        "propose_action",
                        {
                            "kind": "rollout-restart",
                            "target": "pricing-api",
                            "reason": "fix",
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
            executor=lambda p: None,
            approver=approver,
            scope=scope,
            history=history1,
            incident_id=incident.id,
        )

    svc1 = Service(factory1, approval_timeout_s=5.0, store=store1)
    c1 = TestClient(create_app(svc1))
    c1.post(
        "/alerts",
        json={"alerts": [{"status": "firing", "labels": {"alertname": "A1", "severity": "page"}}]},
    )
    assert _wait_for(lambda: svc1.approvals)
    aid = next(iter(svc1.approvals))
    c1.post(f"/approvals/{aid}", json={"approve": True, "approver": "alice"})
    assert _wait_for(lambda: svc1.incidents["inc-1"].status == "closed")
    store1.close()

    # Simulate pod restart: new store, new Service, new ActionHistory
    store2 = StateStore(db)
    history2 = ActionHistory(clock=lambda: 1060.0, store=store2)
    pol = Policy.from_scope(scope, clock=lambda: 1060.0)
    v = pol.decide(
        "rollout-restart", "pricing-api", "auto-tier1", incident="inc-2", history=history2
    )
    assert v.decision == "deny" and "cooldown" in v.reason

    svc2 = Service(factory1, approval_timeout_s=0.1, store=store2)
    assert "inc-1" in svc2.incidents
    assert svc2.incidents["inc-1"].result.diagnosis.component == "pricing-api"
    assert aid in svc2.approvals and svc2.approvals[aid].approved_by == "alice"
    # Opening a new incident gets inc-2, never colliding with restored inc-1.
    inc2 = svc2.open("A2", {"severity": "page"})
    assert inc2 is not None and inc2.id == "inc-2"
    svc2.threads[-1].join(5)
    store2.close()


# ---- notifications -----------------------------------------------------------------------


def test_notifier_sends_approval_recovery_failure_and_rollback_webhooks():
    received: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    notifier = Notifier(
        webhook_url="https://hooks.test/ws",
        slack_url="https://slack.test/hook",
        public_url="https://ws.internal",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    def factory(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "x"})),
                _turn(
                    (
                        "propose_action",
                        {
                            "kind": "scale-deployment",
                            "target": "pricing-api",
                            "reason": "traffic",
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
            executor=lambda p: None,
            approver=approver,
            recovery_check=lambda p: False,
            rollback=lambda p: None,
        )

    svc = Service(factory, approval_timeout_s=5.0, notifier=notifier)
    client = TestClient(create_app(svc))
    client.post(
        "/alerts",
        json={
            "alerts": [{"status": "firing", "labels": {"alertname": "HighLat", "severity": "page"}}]
        },
    )
    assert _wait_for(lambda: svc.approvals)
    aid = next(iter(svc.approvals))
    client.post(f"/approvals/{aid}", json={"approve": True})
    assert _wait_for(lambda: svc.incidents["inc-1"].status == "closed")

    webhook_events = [body["event"] for url, body in received if url == "https://hooks.test/ws"]
    assert webhook_events == ["approval.requested", "recovery.failed", "action.rolled_back"]
    slack_texts = [body["text"] for url, body in received if url == "https://slack.test/hook"]
    assert len(slack_texts) == 3
    assert "https://ws.internal/#" in slack_texts[0]


# ---- post-incident draft write-up --------------------------------------------------------


def test_post_incident_draft_written_with_frontmatter_and_image_tags(tmp_path):
    inbox = tmp_path / "inbox"

    def fake_kubectl(cmd: list[str]) -> tuple[int, str, str]:
        if "deployments" in cmd:
            return (
                0,
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {"name": "pricing-api"},
                                "spec": {
                                    "template": {
                                        "spec": {
                                            "containers": [{"image": "watchstander/pricing:v2"}]
                                        }
                                    }
                                },
                            }
                        ]
                    }
                ),
                "",
            )
        return 0, json.dumps({"items": []}), ""

    tags = workload_image_tags("shop", context="ctx", run=fake_kubectl)
    assert tags == {"pricing-api": "watchstander/pricing:v2"}

    def factory(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "errors"})),
                _turn(
                    (
                        "submit_diagnosis",
                        {
                            "component": "pricing-api",
                            "mechanism": "readiness failure",
                            "summary": "readiness probe failed after rollout",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                Turn("done", (), "end", U, "s"),
            ]
        )
        return Investigator(
            model, _tools(), budget=Budget(max_micros=10**9), mode="read-only", events=events
        )

    svc = Service(
        factory,
        draft_inbox_dir=str(inbox),
        image_tags_fn=lambda: tags,
    )
    svc.open("PricingDown", {"severity": "page"})
    assert _wait_for(lambda: svc.incidents["inc-1"].status == "closed")
    drafts = list(inbox.glob("*.md"))
    assert len(drafts) == 1
    text = drafts[0].read_text(encoding="utf-8")
    _, fm_raw, body = text.split("---", 2)
    fm = yaml.safe_load(fm_raw)
    assert fm["status"] == "draft"
    assert fm["component"] == "pricing-api"
    assert fm["applies_to"] == {"pricing-api": "watchstander/pricing:v2"}
    assert dt.date.fromisoformat(fm["date"])
    assert "readiness probe failed" in body and "[E1]" in body


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")
def test_helm_persistence_pvc_renders_only_when_enabled():
    off = subprocess.run(
        ["helm", "template", "ws", str(CHART)], capture_output=True, text=True, check=True
    ).stdout
    assert "kind: PersistentVolumeClaim" not in off

    on = subprocess.run(
        ["helm", "template", "ws", str(CHART), "--set", "persistence.enabled=true"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(on) if d]
    assert any(d.get("kind") == "PersistentVolumeClaim" for d in docs)
    dep = next(d for d in docs if d.get("kind") == "Deployment")
    mounts = dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert any(m["name"] == "state" and m["mountPath"] == "/var/lib/watchstander" for m in mounts)
