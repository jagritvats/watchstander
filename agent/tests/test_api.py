import time

from fastapi.testclient import TestClient
from watchstander.api import Service, create_app
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.tools.base import Tool

TOOLS = [Tool("prom_query", "", {"promql": {"type": "string"}}, ("promql",), lambda promql: "1")]


def script():
    def t(*calls):
        return Turn(
            "",
            tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)),
            "tool",
            Usage(),
            "s",
        )

    return [
        t(("prom_query", {"promql": "x"})),
        t(
            (
                "submit_diagnosis",
                {
                    "component": "settlement-worker",
                    "mechanism": "consumer stall",
                    "summary": "s",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        t(
            (
                "propose_action",
                {
                    "kind": "scale-deployment",
                    "target": "settlement-worker",
                    "reason": "lag",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        Turn("done", (), "end", Usage(), "s"),
    ]


def service(executed, timeout=5.0, **kw):
    def factory(events, approver, incident):
        return Investigator(
            ScriptedModel(script()),
            TOOLS,
            budget=Budget(max_micros=10**9),
            mode="approve-all",
            events=events,
            executor=executed.append,
            approver=approver,
        )

    return Service(factory, approval_timeout_s=timeout, **kw)


def page(alertname="SettlementLagGrowing", status="firing", severity="page", **labels):
    return {
        "alerts": [
            {
                "status": status,
                "labels": {"alertname": alertname, "severity": severity, **labels},
            }
        ]
    }


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_a_page_opens_an_incident_and_tier2_waits_for_a_human():
    executed = []
    svc = service(executed)
    client = TestClient(create_app(svc))
    opened = client.post("/alerts", json=page()).json()["opened"]
    assert opened == ["inc-1"]
    assert wait_for(lambda: svc.approvals)
    approval_id = next(iter(svc.approvals))
    assert "approve" in client.get("/").text
    assert client.post(f"/approvals/{approval_id}", json={"approve": True}).json()["approved"]
    assert wait_for(lambda: svc.incidents["inc-1"].status == "closed")
    body = client.get("/incidents/inc-1").json()
    assert body["diagnosis"]["component"] == "settlement-worker"
    assert body["proposals"][0]["executed"] is True
    assert len(executed) == 1
    assert any(e["kind"] == "action.executed" for e in body["timeline"])
    assert client.post(f"/approvals/{approval_id}", json={"approve": True}).status_code == 409


def test_unanswered_approval_times_out_as_declined():
    executed = []
    svc = service(executed, timeout=0.1)
    TestClient(create_app(svc)).post("/alerts", json=page())
    assert wait_for(lambda: svc.incidents["inc-1"].status == "closed")
    assert executed == []
    assert svc.incidents["inc-1"].result.proposals[0].executed is False


def test_resolved_or_non_paging_alerts_and_duplicates_are_ignored():
    svc = service([], timeout=2)
    client = TestClient(create_app(svc))
    assert client.post("/alerts", json=page(status="resolved")).json()["opened"] == []
    assert client.post("/alerts", json=page(severity="info")).json()["opened"] == []
    assert client.post("/alerts", json=page()).json()["opened"] == ["inc-1"]
    assert client.post("/alerts", json=page()).json()["opened"] == []  # still investigating
    assert client.post("/approvals/nope", json={"approve": True}).status_code == 404
    assert client.get("/incidents/nope").status_code == 404


def test_with_a_token_answers_need_it_and_who_answered_is_recorded():
    executed = []
    svc = service(executed, approval_token="s3cret")
    client = TestClient(create_app(svc))
    client.post("/alerts", json=page())
    assert wait_for(lambda: svc.approvals)
    approval_id = next(iter(svc.approvals))
    url = f"/approvals/{approval_id}"
    assert client.post(url, json={"approve": True}).status_code == 401
    wrong = {"authorization": "Bearer nope"}
    assert client.post(url, json={"approve": True}, headers=wrong).status_code == 401
    assert executed == []  # nothing was recorded by the refused answers
    ok = client.post(
        url,
        json={"approve": True, "approver": "jagrit"},
        headers={"authorization": "Bearer s3cret"},
    )
    assert ok.status_code == 200 and ok.json()["approved_by"] == "jagrit"
    assert wait_for(lambda: svc.incidents["inc-1"].status == "closed")
    proposal = svc.incidents["inc-1"].result.proposals[0]
    assert proposal.executed and proposal.approved_by == "jagrit"
    decided = svc.incidents["inc-1"].events.of_kind("action.decided")
    assert decided[0]["approved_by"] == "jagrit"


def test_without_a_token_the_answer_is_recorded_as_anonymous():
    svc = service([])
    client = TestClient(create_app(svc))
    client.post("/alerts", json=page())
    assert wait_for(lambda: svc.approvals)
    approval_id = next(iter(svc.approvals))
    body = client.post(f"/approvals/{approval_id}", json={"approve": False}).json()
    assert body["approved_by"] == "anonymous"


def test_the_same_alert_on_another_service_is_its_own_incident():
    svc = service([], timeout=2)
    client = TestClient(create_app(svc))
    assert client.post("/alerts", json=page(service="ledger")).json()["opened"] == ["inc-1"]
    assert client.post("/alerts", json=page(service="ledger")).json()["opened"] == []
    assert client.post("/alerts", json=page(service="worker")).json()["opened"] == ["inc-2"]
