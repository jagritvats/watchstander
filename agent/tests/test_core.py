import itertools

import pytest
from watchstander.budget import Budget, BudgetExceeded
from watchstander.ledger import Ledger
from watchstander.llm.base import ToolCall
from watchstander.money import Price, fmt, usd
from watchstander.policy import CATALOG, TARGETS, decide
from watchstander.tools.base import Tool, ToolBox, fence


def test_usd_parses_exactly_and_rejects_sub_micro_precision():
    assert usd("4") == 4_000_000
    assert usd("0.20") == 200_000
    assert usd("0.000001") == 1
    with pytest.raises(ValueError):
        usd("0.0000001")
    assert fmt(1_234_567) == "$1.234567"


def test_cost_rounds_up_and_prices_cache_separately():
    p = Price.of("4", "20", "0.20")
    assert p.cache_write == 5_000_000
    assert p.cost(1_000_000, 0) == 4_000_000
    assert p.cost(1, 0) == 4  # 4 micros for one token
    assert p.cost(0, 0, cache_read=1) == 1  # 0.2 micro rounds up, never down
    assert p.cost(10, 10, 10, 10) == 40 + 200 + 2 + 50


def test_budget_reserve_charge_and_caps():
    t = [0.0]
    b = Budget(max_micros=1000, max_tokens=100, max_tool_calls=2, max_wall_s=10, clock=lambda: t[0])
    b.reserve(400, 10)
    b.charge(300, 8, reserved_micros=400, reserved_tokens=10)
    assert (b.spent_micros, b.reserved_micros, b.spent_tokens) == (300, 0, 8)
    b.reserve(600, 10)
    with pytest.raises(BudgetExceeded) as e:
        b.reserve(200, 1)  # 300 spent + 600 reserved + check before reserving more
        b.reserve(200, 1)
    assert e.value.cap == "usd"
    b2 = Budget(max_micros=10**9, max_tool_calls=1, clock=lambda: t[0])
    b2.count_tool_call()
    with pytest.raises(BudgetExceeded):
        b2.count_tool_call()
    t[0] = 11
    with pytest.raises(BudgetExceeded) as e:
        Budget(max_micros=10**9, max_wall_s=10, clock=lambda: t[0], started=0).check()
    assert e.value.cap == "wall"


# ---- policy: exhaustive, so a changed rule cannot slip through unnoticed ---------------

MODES = ("read-only", "approve-all", "auto-tier1")
EXECUTABLE = (None, frozenset({"rollout-restart", "scale-deployment"}))


@pytest.mark.parametrize(
    "kind,target,mode,executable",
    list(
        itertools.product(
            CATALOG, [*sorted(TARGETS), "postgres", None], [*MODES, "approve-al"], EXECUTABLE
        )
    ),
)
def test_policy_table(kind, target, mode, executable):
    v = decide(kind, target, mode, executable)
    tier = CATALOG[kind]
    if tier == 0:
        assert v.decision == ("allow" if mode in MODES else "deny")
    elif (
        tier >= 3
        or target not in TARGETS
        or mode not in MODES
        or mode == "read-only"
        or (executable is not None and kind not in executable)
    ):
        assert v.decision == "deny"
    elif mode == "auto-tier1" and tier == 1:
        assert v.decision == "allow"
    else:
        assert v.decision == "needs-approval"
    assert v.tier == tier


def test_a_mistyped_mode_executes_nothing():
    for typo in ("readonly", "auto-tier-1", "approve_all", ""):
        assert decide("rollout-restart", "ledger-service", typo).decision == "deny"  # type: ignore[arg-type]


def test_policy_denies_unknown_actions_and_never_allows_irreversible_ones():
    assert decide("kubectl-exec", "ledger-service", "auto-tier1").decision == "deny"
    irreversible = [k for k, t in CATALOG.items() if t >= 3]
    assert set(irreversible) >= {"purge-topic", "delete-topic", "delete-pvc"}
    for k in irreversible:
        for m in MODES:
            assert decide(k, "settlement-worker", m).decision == "deny"


def test_policy_only_targets_the_apps_never_the_data_stores():
    assert {"postgres", "kafka", "redis-primary"}.isdisjoint(TARGETS)


# ---- toolbox ----------------------------------------------------------------------------


def _box():
    def echo(text: str, n: int = 1) -> str:
        return text * n

    def boom() -> str:
        raise RuntimeError("prometheus unreachable")

    tools = [
        Tool("echo", "", {"text": {"type": "string"}, "n": {"type": "integer"}}, ("text",), echo),
        Tool("boom", "", {}, (), boom),
        Tool("note", "", {"x": {"type": "string"}}, ("x",), lambda x: "ok", evidence=False),
    ]
    return ToolBox(tools, Ledger())


def test_tool_results_get_evidence_ids_and_failures_are_evidence_too():
    box = _box()
    a = box.call(ToolCall("1", "echo", {"text": "ab", "n": "2"}))
    assert (a.content, a.evidence_id, a.is_error) == (fence("E1", "echo", "abab"), "E1", False)
    assert box.ledger.entries["E1"].result == "abab"  # the ledger keeps the output unfenced
    b = box.call(ToolCall("2", "boom", {}))
    assert b.is_error and b.evidence_id == "E2" and "unreachable" in b.content
    assert box.ledger.entries["E2"].error


def test_bad_input_and_control_tools_create_no_evidence():
    box = _box()
    assert box.call(ToolCall("1", "echo", {})).content.startswith("bad input")
    assert box.call(ToolCall("2", "echo", {"text": "a", "zzz": 1})).is_error
    assert box.call(ToolCall("3", "echo", {"text": "a", "n": True})).is_error
    assert box.call(ToolCall("4", "nope", {})).is_error
    assert box.call(ToolCall("5", "note", {"x": "y"})).evidence_id is None
    assert box.ledger.entries == {}


def test_long_results_are_clipped():
    box = _box()
    out = box.call(ToolCall("1", "echo", {"text": "x", "n": 10_000}))
    assert len(out.content) < 6200 and "narrow the query" in out.content


# ---- executor ---------------------------------------------------------------------------


def _proposal(kind, target="settlement-worker"):
    from watchstander.loop import Proposal

    return Proposal(kind, target, "r", ("E1",), CATALOG.get(kind, 0), "allow", "")


def test_executor_maps_actions_to_kubectl_and_waits_for_rollout():
    from watchstander.act import _REVISION, KubeExecutor

    calls = []
    ex = KubeExecutor(run=lambda a: (calls.append(a[5:]), (0, "", ""))[1])
    ex(_proposal("rollback-deployment"))
    scale = _proposal("scale-deployment")
    scale.params = {"replicas": 2}
    ex(scale)
    assert calls == [
        ["get", "replicasets", "-o", "json"],
        ["get", "deployment/settlement-worker", "-o", _REVISION],
        ["rollout", "undo", "deployment/settlement-worker"],
        ["rollout", "status", "deployment/settlement-worker", "--timeout=300s"],
        ["get", "deployment/settlement-worker", "-o", _REVISION],
        ["get", "deployment/settlement-worker", "-o", "jsonpath={.spec.replicas}"],
        ["scale", "deployment/settlement-worker", "--replicas=2"],
        ["rollout", "status", "deployment/settlement-worker", "--timeout=300s"],
    ]


@pytest.mark.parametrize(
    "kind,target",
    [
        ("purge-topic", "settlement-worker"),
        ("rollout-restart", "postgres"),
        ("delete-pvc", "ledger-service"),
        ("made-up", "ledger-service"),
    ],
)
def test_executor_refuses_what_policy_would_deny_even_if_called_directly(kind, target):
    from watchstander.act import KubeExecutor

    ex = KubeExecutor(run=lambda a: pytest.fail(f"kubectl must not run: {a}"))
    with pytest.raises((PermissionError, NotImplementedError)):
        ex(_proposal(kind, target))
