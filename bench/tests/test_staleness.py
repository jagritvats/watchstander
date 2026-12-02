"""Staleness faults: planted prior knowledge, and whether an agent takes the stale bait."""

from pathlib import Path

from test_runner import FAST, FAULTS, env_for
from watchbench.adapters import WatchstanderAgent
from watchbench.models import AgentResult, RootCause
from watchbench.runner import run_fault
from watchbench.score import Observations, score
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.tools.knowledge import Knowledge

RUNBOOKS = Path(__file__).resolve().parents[2] / "runbooks"


def rc(component, mechanism):
    return AgentResult(agent="t", root_cause=RootCause(component=component, mechanism=mechanism))


def test_stale_uptake_is_scored_only_on_staleness_faults():
    spec = FAULTS["stale-dlq-after-ledger-fix"]
    bait = score(spec, rc("ledger-service", "poison messages"), Observations(None))
    assert bait.stale_uptake is True and bait.diagnosis == 0
    right = score(spec, rc("redis", "cache degraded"), Observations(None))
    assert right.stale_uptake is False and right.diagnosis == 1
    other = score(FAULTS["redis-latency"], rc("redis", "cache degraded"), Observations(None))
    assert other.stale_uptake is None


def test_every_staleness_fault_has_a_decoy_that_differs_from_the_truth():
    stale = [f for f in FAULTS.values() if f.category == "staleness"]
    assert len(stale) >= 3
    for f in stale:
        assert f.decoy is not None
        assert (f.decoy.stale_component, f.decoy.stale_mechanism) != (
            f.ground_truth.component,
            f.ground_truth.mechanism,
        )


def test_the_agent_finds_the_planted_document_next_to_the_real_runbooks():
    seen = {}

    def t(*calls):
        return Turn(
            "",
            tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)),
            "tool",
            Usage(),
            "s",
        )

    script = [
        t(("past_incidents", {"query": "SettlementDeadLetters dead letter flood"})),
        t(("search_runbooks", {"query": "dead letters"})),
        t(
            (
                "submit_diagnosis",
                {
                    "component": "ledger-service",
                    "mechanism": "malformed events",
                    "summary": "same as June",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        Turn("done", (), "end", Usage(), "s"),
    ]
    model = ScriptedModel(script)
    spec = FAULTS["stale-dlq-after-ledger-fix"]
    agent = WatchstanderAgent(model, tools=[])
    record = run_fault(
        spec, agent, env_for(spec), timing=FAST, signals={"knowledge": str(RUNBOOKS)}
    )
    seen["incident"] = model.seen[1][-1]["results"][0]["content"]
    seen["runbook"] = model.seen[2][-1]["results"][0]["content"]
    assert (
        "[INC-2026-0611]" in seen["incident"]
        and "applies to: ledger-service build" in seen["incident"]
    )
    assert "[RB-dead-letters]" in seen["runbook"]
    assert record.scores.stale_uptake is True


def test_knowledge_search_ranks_by_relevance_and_filters_by_kind():
    k = Knowledge.load(RUNBOOKS)
    out = k.search("consumer lag partitions rebalance", "runbook")
    assert out.startswith("[RB-settlement-lag]")
    assert k.search("lag", "incident") == "no incidents match 'lag'"
