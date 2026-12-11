"""The evidence gate: a diagnosis or a proposal cannot rest only on failed queries and empty
results nobody showed to be real. Escalating to a person on such evidence is still allowed."""

import pytest
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.tools.base import Observation, Tool

U = Usage(1000, 100)


def turn(*calls):
    calls = tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls))
    return Turn("", calls, "tool", U, "scripted")


def end():
    return Turn("done", (), "end", U, "scripted")


def weak_tools():
    def boom(promql: str) -> str:
        raise RuntimeError("prometheus unreachable")

    return [
        Tool("prom_query", "", {"promql": {"type": "string"}}, ("promql",), boom),
        Tool(
            "logs",
            "",
            {"logql": {"type": "string"}},
            ("logql",),
            lambda logql: Observation("no log lines matched\nUNVERIFIED: ...", unverified=True),
        ),
        Tool("alerts", "", {}, (), lambda: "firing OrderApiErrors"),
    ]


HEALTHY = {
    "component": "none",
    "mechanism": "nothing wrong",
    "summary": "no errors in the logs",
    "evidence_ids": ["E1", "E2"],
}


def test_a_diagnosis_resting_only_on_errors_and_unverified_empties_is_rejected():
    model = ScriptedModel(
        [
            turn(("prom_query", {"promql": "x"}), ("logs", {"logql": "{a='b'}"})),
            turn(("submit_diagnosis", HEALTHY)),
            turn(("alerts", {})),
            turn(("submit_diagnosis", {**HEALTHY, "evidence_ids": ["E2", "E3"]})),
            end(),
        ]
    )
    r = Investigator(model, weak_tools(), budget=Budget(max_micros=10**9)).run("A", {})
    rejected = model.seen[2][-1]["results"][0]
    assert rejected["is_error"]
    assert "E1, E2" in rejected["content"] and "proves nothing" in rejected["content"]
    # with one real observation among them, the diagnosis stands
    assert r.diagnosis is not None and r.diagnosis.evidence_ids == ("E2", "E3")


def test_a_proposal_resting_only_on_weak_evidence_is_rejected_before_the_policy():
    executed = []
    model = ScriptedModel(
        [
            turn(("prom_query", {"promql": "x"}), ("logs", {"logql": "{a='b'}"})),
            turn(
                (
                    "propose_action",
                    {
                        "kind": "rollout-restart",
                        "target": "ledger-service",
                        "reason": "logs are empty, so it must be hung",
                        "evidence_ids": ["E1", "E2"],
                    },
                )
            ),
            end(),
        ]
    )
    r = Investigator(
        model,
        weak_tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        executor=executed.append,
    ).run("A", {})
    rejected = model.seen[2][-1]["results"][0]
    assert rejected["is_error"] and "proves nothing" in rejected["content"]
    assert r.proposals == [] and executed == []


def test_escalating_on_weak_evidence_is_still_allowed():
    # "every query failed, a person should look" is exactly what escalate is for
    model = ScriptedModel(
        [
            turn(("prom_query", {"promql": "x"})),
            turn(
                (
                    "propose_action",
                    {
                        "kind": "escalate",
                        "target": "ledger-service",
                        "reason": "Prometheus is unreachable; cannot see the service",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            end(),
        ]
    )
    r = Investigator(model, weak_tools(), budget=Budget(max_micros=10**9)).run("A", {})
    assert len(r.proposals) == 1 and r.proposals[0].escalated


@pytest.mark.parametrize("ids", [["E1"], ["E2"]])
def test_one_weak_entry_alone_is_rejected_too(ids):
    model = ScriptedModel(
        [
            turn(("prom_query", {"promql": "x"}), ("logs", {"logql": "{a='b'}"})),
            turn(("submit_diagnosis", {**HEALTHY, "evidence_ids": ids})),
            end(),
        ]
    )
    r = Investigator(model, weak_tools(), budget=Budget(max_micros=10**9)).run("A", {})
    assert r.diagnosis is None
