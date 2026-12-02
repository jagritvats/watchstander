import json

import pytest
from watchbench.catalog import load_faults
from watchbench.judge import JudgeDisabled, JudgeVerdict, LLMJudge, judge_agreement
from watchbench.models import AgentResult, Evidence, RootCause
from watchbench.score import Observations, score
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, Turn, Usage

FAULTS = load_faults()


def _spec(fault_id: str = "ledger-pool-exhaustion"):
    return FAULTS[fault_id]


def _agent_result(
    *,
    agent: str = "test-agent",
    component: str | None = "ledger-service",
    mechanism: str | None = "connection-pool-exhaustion",
    summary: str = "Hikari pool saturated on ledger-service.",
    evidence_ids: tuple[str, ...] = ("E1",),
) -> AgentResult:
    return AgentResult(
        agent=agent,
        root_cause=RootCause(
            component=component,
            mechanism=mechanism,
            summary=summary,
            evidence_ids=evidence_ids,
        ),
        evidence=[
            Evidence(
                id="E1",
                tool="prom_query",
                query='hikaricp_connections_pending{service="ledger-service"}',
                finding="pending connections spiked to 42",
            )
        ],
    )


def _row(
    fault_id: str,
    result: AgentResult,
    *,
    valid: bool = True,
    recovered: bool | None = None,
) -> dict:
    spec = FAULTS[fault_id]
    scores = score(spec, result, Observations(recovered=recovered)).as_dict() if valid else None
    return {
        "fault_id": fault_id,
        "agent": result.agent,
        "valid": valid,
        "result": result.model_dump() if valid else None,
        "scores": scores,
        "problems": [],
    }


def _turn(
    payload: dict | str,
    *,
    model: str = "scripted",
    input_tokens: int = 500,
    output_tokens: int = 100,
) -> Turn:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return Turn(
        text=text,
        tool_calls=(),
        stop="end",
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        model=model,
    )


def test_disabled_by_default_raises_without_calling_model():
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 1.0,
                    "rationale": "ok",
                }
            )
        ]
    )
    default_judge = LLMJudge()
    assert default_judge.enabled is False
    with pytest.raises(JudgeDisabled):
        default_judge.evaluate(_spec(), _agent_result())

    judge_with_model = LLMJudge(model=model)
    assert judge_with_model.enabled is False
    with pytest.raises(JudgeDisabled):
        judge_with_model.evaluate(_spec(), _agent_result())
    with pytest.raises(JudgeDisabled):
        judge_with_model.evaluate_rows([_row("ledger-pool-exhaustion", _agent_result())])
    assert model.seen == []


def test_enabled_without_model_raises_value_error():
    with pytest.raises(ValueError, match="requires a model"):
        LLMJudge(model=None, enabled=True)


def test_missing_root_cause_short_circuits_at_zero_cost():
    model = ScriptedModel(
        turns=[_turn("should never be consumed", model="claude-haiku-5-5")],
        name="claude-haiku-5-5",
        local=False,
    )
    judge = LLMJudge(model=model, enabled=True, max_micros=10)
    verdict = judge.evaluate(_spec(), AgentResult(agent="silent-agent", root_cause=None))

    assert model.seen == []
    assert verdict.fault_id == "ledger-pool-exhaustion"
    assert verdict.agent == "silent-agent"
    assert verdict.score == 0.0
    assert verdict.matches_component is False
    assert verdict.matches_mechanism is False
    assert verdict.grounded is False
    assert verdict.rationale == "no root cause reported"
    assert verdict.cost_micros == 0
    assert verdict.error is None
    assert judge.budget.spent_micros == 0


def test_happy_path_local_model_costs_zero_and_passes_evidence():
    spec = _spec()
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 0.95,
                    "rationale": "Correctly identified Hikari pool exhaustion with metric E1.",
                }
            )
        ],
        name="local-qwen",
        local=True,
    )
    judge = LLMJudge(model=model, enabled=True)
    verdict = judge.evaluate(spec, _agent_result())

    assert len(model.seen) == 1
    prompt = model.seen[0][0]["content"]
    assert spec.ground_truth.component in prompt
    assert spec.ground_truth.mechanism in prompt
    assert "pending connections spiked to 42" in prompt

    assert verdict.score == 0.95
    assert verdict.matches_component is True
    assert verdict.matches_mechanism is True
    assert verdict.grounded is True
    assert verdict.cost_micros == 0
    assert verdict.error is None
    assert verdict.as_dict() == {
        "fault_id": spec.id,
        "agent": "test-agent",
        "score": 0.95,
        "matches_component": True,
        "matches_mechanism": True,
        "grounded": True,
        "rationale": "Correctly identified Hikari pool exhaustion with metric E1.",
        "cost_micros": 0,
        "error": None,
    }


def test_happy_path_priced_cloud_model_charges_integer_micros():
    # claude-haiku-5-5: $0.10 / MTok input (100_000 micros), $0.50 / MTok output (500_000 micros)
    # 1000 input -> 100 micros, 200 output -> 100 micros => 200 micros total.
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": False,
                    "grounded": True,
                    "score": 0.6,
                    "rationale": "Right service, vague mechanism.",
                },
                model="claude-haiku-5-5",
                input_tokens=1000,
                output_tokens=200,
            )
        ],
        name="claude-haiku-5-5",
        local=False,
    )
    judge = LLMJudge(model=model, enabled=True, max_micros=250_000)
    verdict = judge.evaluate(_spec(), _agent_result())

    assert verdict.error is None
    assert verdict.score == 0.6
    assert verdict.matches_component is True
    assert verdict.matches_mechanism is False
    assert isinstance(verdict.cost_micros, int)
    assert verdict.cost_micros == 200
    assert judge.budget.spent_micros == 200
    assert judge.budget.reserved_micros == 0


def test_budget_cap_stops_before_calling_model():
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 1.0,
                    "rationale": "should not run",
                },
                model="claude-haiku-5-5",
            )
        ],
        name="claude-haiku-5-5",
        local=False,
    )
    judge = LLMJudge(model=model, enabled=True, max_micros=10)
    verdict = judge.evaluate(_spec(), _agent_result())

    assert model.seen == []
    assert verdict.score == 0.0
    assert verdict.cost_micros == 0
    assert verdict.error == "budget:usd"
    assert judge.budget.spent_micros == 0
    assert judge.budget.reserved_micros == 0


def test_custom_budget_instance_is_respected():
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 1.0,
                    "rationale": "first",
                },
                model="claude-haiku-5-5",
                input_tokens=2000,
                output_tokens=400,
            ),
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 1.0,
                    "rationale": "second",
                },
                model="claude-haiku-5-5",
            ),
        ],
        name="claude-haiku-5-5",
        local=False,
    )
    budget = Budget(max_micros=450)
    judge = LLMJudge(model=model, enabled=True, budget=budget)

    first = judge.evaluate(_spec(), _agent_result())
    second = judge.evaluate(_spec(), _agent_result())

    assert first.error is None
    assert first.cost_micros == 400
    assert second.error == "budget:usd"
    assert second.cost_micros == 0
    assert len(model.seen) == 1


@pytest.mark.parametrize(
    "raw_text,expected_score",
    [
        (
            '```json\n{"matches_component": true, "matches_mechanism": true, '
            '"grounded": true, "score": 0.9, "rationale": "fenced"}\n```',
            0.9,
        ),
        (
            'Here is my verdict:\n{"matches_component": true, "matches_mechanism": false, '
            '"grounded": true, "score": 1.5, "rationale": "clamped high"}\nThanks!',
            1.0,
        ),
        (
            'Note {not valid json} -> {"matches_component": false, "matches_mechanism": false, '
            '"grounded": false, "score": -0.25, "rationale": "clamped low"}',
            0.0,
        ),
    ],
)
def test_fenced_noisy_json_and_score_clamping(raw_text, expected_score):
    model = ScriptedModel(turns=[_turn(raw_text)])
    judge = LLMJudge(model=model, enabled=True)
    verdict = judge.evaluate(_spec(), _agent_result())

    assert verdict.error is None
    assert verdict.score == expected_score


@pytest.mark.parametrize(
    "bad_text",
    [
        "I am not sure what happened here.",
        '{"matches_component": "yes", "matches_mechanism": true, "grounded": true, "score": 0.8}',
        '{"matches_component": true, "score": 0.8}',
        '{"matches_component": true, "matches_mechanism": true, "grounded": true, "score": true}',
    ],
)
def test_unparseable_response_returns_error_verdict_with_cost(bad_text):
    model = ScriptedModel(
        turns=[_turn(bad_text, model="claude-haiku-5-5", input_tokens=500, output_tokens=100)],
        name="claude-haiku-5-5",
        local=False,
    )
    judge = LLMJudge(model=model, enabled=True)
    verdict = judge.evaluate(_spec(), _agent_result())

    assert verdict.error == "unparseable judge response"
    assert verdict.score == 0.0
    assert verdict.matches_component is False
    assert verdict.matches_mechanism is False
    assert verdict.grounded is False
    assert verdict.cost_micros == 100


def test_evaluate_rows_skips_invalid_and_unknown_faults():
    valid_result = _agent_result()
    rows = [
        {"fault_id": "ledger-pool-exhaustion", "agent": "a", "valid": False, "result": None},
        {
            "fault_id": "unknown-fault-id",
            "agent": "a",
            "valid": True,
            "result": valid_result.model_dump(),
        },
        _row("ledger-pool-exhaustion", valid_result),
    ]
    model = ScriptedModel(
        turns=[
            _turn(
                {
                    "matches_component": True,
                    "matches_mechanism": True,
                    "grounded": True,
                    "score": 1.0,
                    "rationale": "solid",
                }
            )
        ]
    )
    judge = LLMJudge(model=model, enabled=True)
    verdicts = judge.evaluate_rows(rows)

    assert len(verdicts) == 1
    assert verdicts[0].fault_id == "ledger-pool-exhaustion"
    assert verdicts[0].score == 1.0


def test_judge_agreement_perfect():
    r_ok = _row("ledger-pool-exhaustion", _agent_result(agent="a"))
    r_bad = _row(
        "kafka-poison-dlq",
        _agent_result(agent="a", component="redis", mechanism="cache-degraded"),
    )
    verdicts = [
        JudgeVerdict(
            fault_id="ledger-pool-exhaustion",
            agent="a",
            score=0.95,
            matches_component=True,
            matches_mechanism=True,
            grounded=True,
            rationale="exact match",
            cost_micros=150,
        ),
        JudgeVerdict(
            fault_id="kafka-poison-dlq",
            agent="a",
            score=0.1,
            matches_component=False,
            matches_mechanism=False,
            grounded=False,
            rationale="wrong",
            cost_micros=120,
        ),
    ]

    metrics = judge_agreement(verdicts, [r_ok, r_bad])
    assert metrics == {
        "compared": 2,
        "exact_agreement": 1.0,
        "cohen_kappa": 1.0,
        "component_agreement": 1.0,
        "mechanism_agreement": 1.0,
        "total_cost_micros": 270,
    }


def test_judge_agreement_partial_disagreement_and_skips_errors():
    rows = [
        # exact: pass (comp=T, mech=T) -> judge: pass (comp=T, mech=T) [agree]
        _row("ledger-pool-exhaustion", _agent_result(agent="a")),
        # exact: fail (comp=T, mech=F) -> judge: pass (comp=T, mech=T) [disagree on full & mech]
        _row(
            "kafka-poison-dlq",
            _agent_result(agent="a", component="ledger-service", mechanism="memory-leak"),
        ),
        # exact: fail (comp=F, mech=F) -> judge: fail (comp=F, mech=F) [agree]
        _row(
            "redis-latency",
            _agent_result(agent="a", component="postgres", mechanism="slow-dependency"),
        ),
        # exact: pass (comp=T, mech=T) -> judge: fail (comp=T, mech=F) [disagree on full & mech]
        _row(
            "settlement-bad-config",
            _agent_result(agent="a", component="settlement-worker", mechanism="bad-config"),
        ),
    ]
    verdicts = [
        JudgeVerdict("ledger-pool-exhaustion", "a", 0.9, True, True, True, "ok", cost_micros=100),
        JudgeVerdict("kafka-poison-dlq", "a", 0.8, True, True, True, "generous", cost_micros=100),
        JudgeVerdict("redis-latency", "a", 0.2, False, False, False, "wrong", cost_micros=100),
        JudgeVerdict("settlement-bad-config", "a", 0.5, True, False, True, "har", cost_micros=100),
        JudgeVerdict(
            "control-traffic-spike",
            "a",
            0.0,
            False,
            False,
            False,
            "",
            cost_micros=50,
            error="unparseable judge response",
        ),
    ]

    metrics = judge_agreement(verdicts, rows, threshold=0.75)
    # p_o = 2/4 = 0.5; p_exact+ = 2/4 = 0.5; p_judge+ = 2/4 = 0.5 => p_e = 0.5 => kappa = 0.0
    assert metrics["compared"] == 4
    assert metrics["exact_agreement"] == pytest.approx(0.5)
    assert metrics["cohen_kappa"] == pytest.approx(0.0)
    assert metrics["component_agreement"] == pytest.approx(1.0)
    assert metrics["mechanism_agreement"] == pytest.approx(0.5)
    assert metrics["total_cost_micros"] == 450


def test_judge_agreement_all_positive_edge_case():
    rows = [
        _row("ledger-pool-exhaustion", _agent_result(agent="a")),
        _row(
            "settlement-bad-config",
            _agent_result(agent="a", component="settlement-worker", mechanism="bad-config"),
        ),
    ]
    verdicts = [
        JudgeVerdict("ledger-pool-exhaustion", "a", 0.9, True, True, True, "ok", cost_micros=10),
        JudgeVerdict("settlement-bad-config", "a", 0.85, True, True, True, "ok", cost_micros=15),
    ]
    metrics = judge_agreement(verdicts, rows)
    assert metrics["compared"] == 2
    assert metrics["exact_agreement"] == 1.0
    assert metrics["cohen_kappa"] == 1.0
    assert metrics["total_cost_micros"] == 25


def test_judge_agreement_empty_input():
    metrics = judge_agreement([], [])
    assert metrics == {
        "compared": 0,
        "exact_agreement": None,
        "cohen_kappa": None,
        "component_agreement": None,
        "mechanism_agreement": None,
        "total_cost_micros": 0,
    }
