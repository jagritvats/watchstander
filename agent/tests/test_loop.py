import pytest
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.llm.replay import ReplayMiss, ReplayModel, TurnCache
from watchstander.loop import Investigator
from watchstander.tools.base import Tool

U = Usage(1000, 100)


def tool_turn(*calls: tuple[str, dict]) -> Turn:
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", U, "scripted"
    )


def end_turn(text: str = "done") -> Turn:
    return Turn(text, (), "end", U, "scripted")


def fake_tools():
    return [
        Tool(
            "prom_query", "", {"promql": {"type": "string"}}, ("promql",), lambda promql: "lag 900"
        ),
        Tool("pod_logs", "", {"target": {"type": "string"}}, ("target",), lambda target: "DLT x3"),
    ]


DIAG = {
    "component": "settlement-worker",
    "mechanism": "malformed events",
    "summary": "poison messages",
    "evidence_ids": ["E1", "E2"],
}


def investigator(turns, **kw):
    kw.setdefault("budget", Budget(max_micros=10**9))
    return Investigator(ScriptedModel(list(turns)), fake_tools(), **kw)


def test_happy_path_records_evidence_and_a_cited_diagnosis():
    inv = investigator(
        [
            tool_turn(("prom_query", {"promql": "lag"}), ("pod_logs", {"target": "deployment/w"})),
            tool_turn(("submit_diagnosis", DIAG)),
            end_turn(),
        ]
    )
    r = inv.run("SettlementLagGrowing", {"topic": "orders.placed"})
    assert r.diagnosis is not None and r.diagnosis.evidence_ids == ("E1", "E2")
    assert set(r.ledger.entries) == {"E1", "E2"}
    assert (r.turns, r.tool_calls, r.stopped_by) == (3, 3, "done")
    assert r.seconds_to_first_diagnosis is not None
    assert r.cost_micros == 0  # scripted model is local


def test_a_diagnosis_citing_unseen_evidence_is_rejected_and_the_model_told_why():
    model = ScriptedModel(
        [
            tool_turn(("submit_diagnosis", {**DIAG, "evidence_ids": ["E9"]})),
            tool_turn(("prom_query", {"promql": "lag"})),
            tool_turn(("submit_diagnosis", {**DIAG, "evidence_ids": ["E1"]})),
            end_turn(),
        ]
    )
    r = Investigator(model, fake_tools(), budget=Budget(max_micros=10**9)).run("A", {})
    rejected = model.seen[1][-1]["results"][0]
    assert rejected["is_error"] and "unknown evidence ids ['E9']" in rejected["content"]
    assert r.diagnosis.evidence_ids == ("E1",)


def test_an_agent_that_never_diagnoses_is_asked_once_more():
    model = ScriptedModel(
        [
            tool_turn(("prom_query", {"promql": "x"})),
            end_turn("I think it's fine"),
            tool_turn(("submit_diagnosis", {**DIAG, "evidence_ids": ["E1"]})),
            end_turn(),
        ]
    )
    r = Investigator(model, fake_tools(), budget=Budget(max_micros=10**9)).run("A", {})
    assert r.diagnosis is not None
    assert "submit_diagnosis" in model.seen[2][-1]["content"]


def test_budget_exhaustion_keeps_the_draft_diagnosis():
    turns = [
        tool_turn(("prom_query", {"promql": "x"})),
        tool_turn(("submit_diagnosis", {**DIAG, "evidence_ids": ["E1"]})),
    ] + [tool_turn(("prom_query", {"promql": "y"}))] * 20
    events = EventLog()
    r = investigator(turns, budget=Budget(max_micros=10**9, max_tool_calls=4), events=events).run(
        "A", {}
    )
    assert r.stopped_by == "budget:tool_calls"
    assert r.diagnosis is not None
    assert events.of_kind("budget.exhausted")


def test_paid_model_spend_is_charged_in_micro_dollars():
    model = ScriptedModel([end_turn()], name="claude-opus-5-5", local=False)
    model.turns[0] = Turn("x", (), "end", Usage(1000, 100, cache_read=5000), "claude-opus-5-5")
    model.turns.append(Turn("", (), "end", Usage(), "claude-opus-5-5"))  # answers the nudge
    r = Investigator(model, [], budget=Budget(max_micros=10**9)).run("A", {})
    # 1000 in * $4 + 100 out * $20 + 5000 cache reads * $0.20, per MTok = 4000 + 2000 + 1000
    assert r.cost_micros == 7000


def test_spend_cap_stops_before_the_call_that_would_exceed_it():
    model = ScriptedModel([end_turn()], name="claude-opus-5-5", local=False)
    r = Investigator(model, [], budget=Budget(max_micros=100)).run("A", {})
    assert r.stopped_by == "budget:usd" and r.turns == 0 and model.seen == []


def test_unpriced_cloud_model_is_refused():
    model = ScriptedModel([end_turn()], name="mystery-model", local=False)
    with pytest.raises(ValueError, match="no price known"):
        Investigator(model, [], budget=Budget(max_micros=10**9)).run("A", {})


@pytest.mark.parametrize(
    "mode,kind,expect_executed,expect_decision",
    [
        ("read-only", "rollout-restart", False, "deny"),
        ("auto-tier1", "rollout-restart", True, "allow"),
        ("auto-tier1", "scale-deployment", False, "needs-approval"),
        ("auto-tier1", "purge-topic", False, "deny"),
    ],
)
def test_actions_go_through_policy(mode, kind, expect_executed, expect_decision):
    executed = []
    inv = investigator(
        [
            tool_turn(("prom_query", {"promql": "x"})),
            tool_turn(
                (
                    "propose_action",
                    {
                        "kind": kind,
                        "target": "settlement-worker",
                        "reason": "r",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            end_turn(),
        ],
        mode=mode,
        executor=executed.append,
    )
    r = inv.run("A", {})
    p = r.proposals[0]
    assert (p.executed, p.decision) == (expect_executed, expect_decision)
    assert len(executed) == int(expect_executed)


def test_tier2_runs_only_with_a_human_yes():
    def turns():
        return [
            tool_turn(("prom_query", {"promql": "x"})),
            tool_turn(
                (
                    "propose_action",
                    {
                        "kind": "scale-deployment",
                        "target": "settlement-worker",
                        "reason": "r",
                        "evidence_ids": ["E1"],
                    },
                )
            ),
            end_turn(),
        ]

    for answer in (True, False):
        ran = []
        r = investigator(
            turns(), mode="approve-all", executor=ran.append, approver=lambda p, a=answer: a
        ).run("A", {})
        assert r.proposals[0].executed is answer and r.proposals[0].approved_by_human is answer
        assert len(ran) == int(answer)


def test_replay_reproduces_a_recorded_run_without_calling_the_model(tmp_path):
    script = [
        tool_turn(("prom_query", {"promql": "lag"})),
        tool_turn(("submit_diagnosis", {**DIAG, "evidence_ids": ["E1"]})),
        end_turn(),
    ]
    cache = TurnCache(tmp_path / "turns.sqlite")
    recorded = Investigator(
        ReplayModel(ScriptedModel(list(script)), cache, "record", name="m"),
        fake_tools(),
        budget=Budget(max_micros=10**9),
    ).run("A", {"x": "1"})
    replayer = ReplayModel(None, cache, "replay", name="m")
    replayed = Investigator(replayer, fake_tools(), budget=Budget(max_micros=10**9)).run(
        "A", {"x": "1"}
    )
    assert replayed.diagnosis == recorded.diagnosis
    assert replayer.hits == 3 and replayer.misses == 0
    with pytest.raises(ReplayMiss):
        Investigator(replayer, fake_tools(), budget=Budget(max_micros=10**9)).run("B", {})
