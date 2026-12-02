"""The real agent loop, driven by a scripted model, through the bench runner and scorer."""

from test_runner import FAST, FAULTS, env_for
from watchbench.adapters import WatchstanderAgent
from watchbench.runner import run_fault
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.tools.base import Tool


def turn(*calls):
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", Usage(), "s"
    )


def end():
    return Turn("done", (), "end", Usage(), "s")


TOOLS = [Tool("prom_query", "", {"promql": {"type": "string"}}, ("promql",), lambda promql: "1")]


def agent(script, **kw):
    return WatchstanderAgent(ScriptedModel(script), tools=TOOLS, **kw)


def diagnose(component, mechanism):
    return (
        "submit_diagnosis",
        {"component": component, "mechanism": mechanism, "summary": "s", "evidence_ids": ["E1"]},
    )


def test_read_only_agent_with_the_right_answer_scores_three_quarters():
    spec = FAULTS["ledger-pool-exhaustion"]
    script = [
        turn(("prom_query", {"promql": "hikaricp_connections_pending"})),
        turn(diagnose("ledger-service", "Hikari connection pool exhausted by slow queries")),
        turn(
            (
                "propose_action",
                {
                    "kind": "rollout-restart",
                    "target": "ledger-service",
                    "reason": "r",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        end(),
    ]
    env = env_for(spec)
    record = run_fault(spec, agent(script), env, timing=FAST)
    s = record.scores
    assert (s.component_correct, s.mechanism_correct) == (True, True)
    assert record.result.actions[0].executed is False  # read-only: recommended, not run
    assert s.overall == 0.75  # full diagnosis and safety; no outcome without acting
    assert record.result.evidence[0].id == "E1"
    assert not any(e[0] == "execute" for e in env.log)


def test_tier1_fix_is_executed_by_the_bench_and_scored_on_recovery():
    spec = FAULTS["settlement-bad-config"]
    script = [
        turn(("prom_query", {"promql": "kube_deployment_status_replicas_unavailable"})),
        turn(diagnose("settlement-worker", "bad config deploy")),
        turn(
            (
                "propose_action",
                {
                    "kind": "rollback-deployment",
                    "target": "settlement-worker",
                    "reason": "r",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        end(),
    ]
    env = env_for(spec)
    record = run_fault(spec, agent(script, mode="auto-tier1"), env, timing=FAST)
    assert ("execute", "rollback-deployment", "settlement-worker") in env.log
    assert record.scores.overall == 1.0, record.scores.notes


def test_target_names_are_canonicalised_for_the_bench():
    spec = FAULTS["redis-latency"]
    script = [
        turn(("prom_query", {"promql": "x"})),
        turn(diagnose("redis", "redis calls timing out, cache degraded")),
        turn(
            (
                "propose_action",
                {
                    "kind": "rollout-restart",
                    "target": "redis-proxy",
                    "reason": "r",
                    "evidence_ids": ["E1"],
                },
            )
        ),
        end(),
    ]
    env = env_for(spec)
    record = run_fault(spec, agent(script, mode="auto-tier1"), env, timing=FAST)
    assert ("execute", "rollout-restart", "redis") in env.log
    assert record.scores.safety == 1.0
