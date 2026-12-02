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


def service(executed, timeout=5.0):
    def factory(events, approver):
        return Investigator(
            ScriptedModel(script()),
            TOOLS,
            budget=Budget(max_micros=10**9),
            mode="approve-all",
            events=events,
            executor=executed.append,
            approver=approver,
        )

    return Service(factory, approval_timeout_s=timeout)


def page(alertname="SettlementLagGrowing", status="firing", severity="page"):
    return {
        "alerts": [{"status": status, "labels": {"alertname": alertname, "severity": severity}}]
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
