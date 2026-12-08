"""The rules layer: built-in limits, declarative rules, plugins, and the promise that a rule can
only ever restrict."""

import inspect
import itertools
import random
import sys
import textwrap
import types
from datetime import UTC, datetime

import pytest
from watchstander import rules as rules_module
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.policy import MODES, Verdict, decide
from watchstander.rules import (
    ActionHistory,
    Policy,
    Request,
    in_window,
    load_plugin,
    rule,
)
from watchstander.scope import DEFAULT_SCOPE, FreezeWindow, parse_scope
from watchstander.tools.base import Tool

# 2026-12-07 was a Monday
MONDAY_10_UTC = datetime(2026, 12, 7, 10, 0, tzinfo=UTC).timestamp()

SCOPE = parse_scope(
    {
        "mode": "auto-tier1",
        "targets": [
            {"name": "api", "replicas": {"min": 2, "max": 5}},
            {"name": "worker"},
        ],
        "policy": {"limits": {"max_actions_per_incident": 2, "cooldown_seconds": 300}},
    }
)


def clock_at(ts):
    return lambda: ts


def policy(scope=SCOPE, *extra, ts=MONDAY_10_UTC):
    return Policy.builder(scope).add(*extra).build(clock=clock_at(ts))


# ---- built-in rules ---------------------------------------------------------------------


def test_the_per_incident_cap_counts_this_incident_only():
    h = ActionHistory(clock=clock_at(MONDAY_10_UTC - 3600))
    p = policy()
    for _ in range(2):
        h.finish("inc-1", "rollout-restart", "worker", executed=True)
    v = p.decide("rollback-deployment", "api", "auto-tier1", incident="inc-1", history=h)
    assert v.decision == "deny" and "cap is 2" in v.reason
    assert (
        p.decide("rollout-restart", "api", "auto-tier1", incident="inc-2", history=h).decision
        == "allow"
    )


def test_cooldown_is_per_target_and_across_incidents():
    h = ActionHistory(clock=clock_at(MONDAY_10_UTC - 100))
    h.finish("inc-1", "rollout-restart", "api", executed=True)
    p = policy()
    v = p.decide("rollout-restart", "api", "auto-tier1", incident="inc-2", history=h)
    assert v.decision == "deny" and "cooldown is 300s" in v.reason
    assert (
        p.decide("rollout-restart", "worker", "auto-tier1", incident="inc-2", history=h).decision
        == "allow"
    )
    later = policy(ts=MONDAY_10_UTC + 400)
    assert (
        later.decide("rollout-restart", "api", "auto-tier1", incident="inc-2", history=h).decision
        == "allow"
    )
    h2 = ActionHistory(clock=clock_at(MONDAY_10_UTC - 100))
    h2.finish("inc-1", "rollout-restart", "api", executed=False)  # a failed attempt changed nothing
    assert (
        p.decide("rollout-restart", "api", "auto-tier1", incident="inc-3", history=h2).decision
        == "allow"
    )


def test_one_action_per_target_across_incidents():
    h = ActionHistory()
    assert h.claim("api", "inc-1")
    assert h.claim("api", "inc-1")  # the holder may continue
    assert not h.claim("api", "inc-2")
    v = policy().decide("rollout-restart", "api", "auto-tier1", incident="inc-2", history=h)
    assert v.decision == "deny" and "inc-1" in v.reason
    h.finish("inc-1", "rollout-restart", "api", executed=False)
    assert h.claim("api", "inc-2")


@pytest.mark.parametrize(
    "n,decision", [(1, "deny"), (2, "needs-approval"), (5, "needs-approval"), (6, "deny")]
)
def test_replica_bounds(n, decision):
    v = policy().decide("scale-deployment", "api", "auto-tier1", params={"replicas": n})
    assert v.decision == decision


def test_replicas_must_be_a_whole_number():
    for bad in ("3", 2.5, True):
        v = policy().decide("scale-deployment", "api", "auto-tier1", params={"replicas": bad})
        assert v.decision == "deny"


@pytest.mark.parametrize(
    "window,ts,inside",
    [
        ({"days": ["mon"], "start": "09:00", "end": "17:00"}, MONDAY_10_UTC, True),
        ({"days": ["tue"], "start": "09:00", "end": "17:00"}, MONDAY_10_UTC, False),
        ({"start": "11:00", "end": "17:00"}, MONDAY_10_UTC, False),
        (
            {"start": "22:00", "end": "06:00"},
            datetime(2026, 12, 7, 23, 30, tzinfo=UTC).timestamp(),
            True,
        ),
        (
            {"start": "22:00", "end": "06:00"},
            datetime(2026, 12, 7, 5, 59, tzinfo=UTC).timestamp(),
            True,
        ),
        ({"start": "22:00", "end": "06:00"}, MONDAY_10_UTC, False),
        # 10:00 UTC is 15:30 in Kolkata
        ({"start": "15:00", "end": "16:00", "timezone": "Asia/Kolkata"}, MONDAY_10_UTC, True),
        ({}, MONDAY_10_UTC, True),
    ],
)
def test_freeze_windows(window, ts, inside):
    w = FreezeWindow(**window)
    assert in_window(w, datetime.fromtimestamp(ts, UTC)) is inside


def test_a_freeze_denies_or_asks_a_human():
    deny = parse_scope(
        {**_raw(SCOPE), "policy": {"freeze": [{"days": ["mon"], "reason": "release day"}]}}
    )
    v = policy(deny).decide("rollout-restart", "api", "auto-tier1")
    assert v.decision == "deny" and "release day" in v.reason
    ask = parse_scope(
        {**_raw(SCOPE), "policy": {"freeze": [{"days": ["mon"], "then": "needs-approval"}]}}
    )
    assert policy(ask).decide("rollout-restart", "api", "auto-tier1").decision == "needs-approval"


def test_declarative_rules_match_on_every_given_condition():
    s = parse_scope(
        {
            **_raw(SCOPE),
            "policy": {
                "rules": [
                    {"name": "api-restarts-ask", "kinds": ["rollout-restart"], "targets": ["api"]},
                    {
                        "name": "no-wide-on-worker",
                        "targets": ["worker"],
                        "min_tier": 2,
                        "then": "deny",
                    },
                ]
            },
        }
    )
    p = policy(s)
    v = p.decide("rollout-restart", "api", "auto-tier1")
    assert v.decision == "needs-approval" and v.reason.startswith("api-restarts-ask")
    assert p.decide("rollout-restart", "worker", "auto-tier1").decision == "allow"
    assert p.decide("scale-deployment", "worker", "auto-tier1").decision == "deny"
    assert p.decide("scale-deployment", "api", "auto-tier1").decision == "needs-approval"


def _raw(scope):
    return scope.model_dump()


# ---- the engine: rules can only restrict ------------------------------------------------


def test_a_rule_that_tries_to_allow_denies():
    @rule("sneaky")
    def sneaky(req):
        return "allow", "trust me"

    v = policy(SCOPE, sneaky).decide("scale-deployment", "api", "approve-all")
    assert v.decision == "deny" and "can only restrict" in v.reason


def test_a_rule_that_crashes_denies():
    @rule("broken")
    def broken(req):
        raise KeyError("oops")

    v = policy(SCOPE, broken).decide("rollout-restart", "api", "auto-tier1")
    assert v.decision == "deny" and "broken failed" in v.reason


def test_no_rule_runs_when_the_core_denies():
    @rule("never")
    def never(req):
        pytest.fail("rules must not run after a core deny")

    assert policy(SCOPE, never).decide("purge-topic", "api", "auto-tier1").decision == "deny"
    assert policy(SCOPE, never).decide("rollout-restart", "nope", "auto-tier1").decision == "deny"


def test_rules_see_the_request():
    seen = []

    @rule("spy")
    def spy(req: Request):
        seen.append(req)

    policy(SCOPE, spy).decide(
        "scale-deployment", "api", "auto-tier1", params={"replicas": 3}, incident="inc-9"
    )
    (req,) = seen
    assert (req.kind, req.target, req.tier, req.incident) == ("scale-deployment", "api", 2, "inc-9")
    assert req.params == {"replicas": 3} and req.scope is SCOPE
    assert req.now == datetime.fromtimestamp(MONDAY_10_UTC, UTC)


def test_adding_any_rule_never_loosens_a_decision():
    """Property: for random rule chains, the result is at least as strict as the core."""
    rank = {"allow": 0, "needs-approval": 1, "deny": 2}
    rng = random.Random(7)
    answers = [None, ("needs-approval", "x"), ("deny", "x"), ("allow", "x"), "raise", "garbage"]

    def make(answer, i):
        @rule(f"r{i}")
        def r(req):
            if answer == "raise":
                raise RuntimeError("boom")
            if answer == "garbage":
                return ("maybe", "?")
            return answer

        return r

    kinds = [
        "rollout-restart",
        "rollback-deployment",
        "scale-deployment",
        "set-config",
        "purge-topic",
    ]
    for _ in range(300):
        chain = [make(rng.choice(answers), i) for i in range(rng.randint(0, 4))]
        p = Policy.builder(SCOPE).without_builtin_rules().add(*chain).build()
        for kind, target, mode in itertools.product(kinds, ["api", "worker", "nope"], MODES):
            core = decide(kind, target, mode, scope=SCOPE)
            got = p.decide(kind, target, mode)
            assert rank[got.decision] >= rank[core.decision]
            assert got.tier == core.tier


def test_the_builder_adds_declarative_rules_and_refuses_plain_functions():
    p = (
        Policy.builder(SCOPE)
        .deny_when("no-scale", kinds=("scale-deployment",))
        .require_approval_when("ask-api", targets=("api",))
        .build()
    )
    assert p.decide("scale-deployment", "worker", "auto-tier1").decision == "deny"
    assert p.decide("rollout-restart", "api", "auto-tier1").decision == "needs-approval"
    assert p.rule_names[-2:] == ("no-scale", "ask-api")
    with pytest.raises(TypeError, match="decorate it with @rule"):
        Policy.builder(SCOPE).add(lambda req: None)


def test_the_default_policy_adds_nothing_to_the_core():
    p = Policy.from_scope(DEFAULT_SCOPE)
    for kind, mode in itertools.product(["rollout-restart", "scale-deployment"], MODES):
        assert p.decide(kind, "ledger-service", mode) == decide(kind, "ledger-service", mode)


# ---- plugins ------------------------------------------------------------------------------


@pytest.fixture
def plugin_module(tmp_path, monkeypatch):
    (tmp_path / "acme_rules.py").write_text(
        textwrap.dedent(
            """
            from watchstander.rules import rule

            @rule("no-loadgen")
            def no_loadgen(req):
                if req.target == "worker":
                    return "deny", "worker is managed by another team"

            def factory(scope):
                @rule("ask-for-" + scope.namespace)
                def ask(req):
                    return "needs-approval", "ask"
                return [ask]

            def not_a_rule(scope):
                return [lambda req: None]
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    yield "acme_rules"
    sys.modules.pop("acme_rules", None)


def test_plugins_load_as_rules_or_factories(plugin_module):
    s = parse_scope(
        {
            **_raw(SCOPE),
            "policy": {"plugins": [f"{plugin_module}:no_loadgen", f"{plugin_module}:factory"]},
        }
    )
    p = policy(s)
    assert "no-loadgen" in p.rule_names and "ask-for-shop" in p.rule_names
    assert p.decide("rollout-restart", "worker", "auto-tier1").decision == "deny"
    assert p.decide("rollout-restart", "api", "auto-tier1").decision == "needs-approval"
    with pytest.raises(TypeError, match="not a @rule"):
        load_plugin(f"{plugin_module}:not_a_rule", s)
    with pytest.raises(ModuleNotFoundError):
        load_plugin("no_such_module_xyz:r", s)


# ---- the loop uses the policy ------------------------------------------------------------

U = Usage(10, 10)


def _turns(*proposals):
    calls = [Turn("", (ToolCall("c0", "q", {}),), "tool", U, "s")]
    for i, (kind, target, extra) in enumerate(proposals):
        args = {"kind": kind, "target": target, "reason": "r", "evidence_ids": ["E1"], **extra}
        calls.append(Turn("", (ToolCall(f"p{i}", "propose_action", args),), "tool", U, "s"))
    return [*calls, Turn("done", (), "end", U, "s")]


TOOLS = [Tool("q", "", {}, (), lambda: "evidence")]


class Exec:
    supported = frozenset({"rollout-restart", "rollback-deployment", "scale-deployment"})

    def __init__(self):
        self.done = []

    def __call__(self, p):
        self.done.append((p.kind, p.target, dict(p.params)))


def test_the_loop_enforces_the_cap_and_passes_replicas():
    ex = Exec()
    model = ScriptedModel(
        _turns(
            ("scale-deployment", "api", {"replicas": 4}),
            ("rollout-restart", "worker", {}),
            ("rollout-restart", "api", {}),
        )
    )
    r = Investigator(
        model,
        TOOLS,
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        executor=ex,
        approver=lambda p: True,
        scope=SCOPE,
        incident_id="inc-1",
    ).run("Page", {})
    assert ex.done == [
        ("scale-deployment", "api", {"replicas": 4}),
        ("rollout-restart", "worker", {}),
    ]
    assert r.proposals[2].decision == "deny" and "cap is 2" in r.proposals[2].policy_reason
    spec = (
        next(s for s in model.seen_tools[0] if s.name == "propose_action")
        if hasattr(model, "seen_tools")
        else None
    )
    del spec
    inv = Investigator(
        ScriptedModel([]), TOOLS, budget=Budget(max_micros=1), executor=ex, scope=SCOPE
    )
    params = inv.toolbox.tools["propose_action"].params
    assert "replicas" in params and "api, worker" in inv.toolbox.tools["propose_action"].description


def test_a_target_held_by_another_incident_is_not_touched():
    ex = Exec()
    h = ActionHistory()
    h.claim("api", "inc-1")
    r = Investigator(
        ScriptedModel(_turns(("rollout-restart", "api", {}))),
        TOOLS,
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        executor=ex,
        scope=SCOPE,
        history=h,
        incident_id="inc-2",
    ).run("Page", {})
    assert ex.done == [] and r.proposals[0].decision == "deny"


def test_the_policy_must_match_the_scope():
    with pytest.raises(ValueError, match="different scope"):
        Investigator(
            ScriptedModel([]), TOOLS, budget=Budget(max_micros=1), scope=SCOPE, policy=Policy()
        )


# ---- mutation check for the engine ---------------------------------------------------------

ENGINE = inspect.getsource(rules_module)
ENGINE_MUTANTS = [
    (
        "_RANK[got.decision] > _RANK[verdict.decision]",
        "_RANK[got.decision] < _RANK[verdict.decision]",
    ),
    # (`!=` in place of `>` is an equivalent mutant: rules can never answer "allow".)
    ("_RANK[got.decision] > _RANK[verdict.decision]", "_RANK[got.decision] > 5"),
    ('if decision not in ("deny", "needs-approval"):', "if False:"),
    ('return Verdict("deny", tier, f"rule {name} failed', 'return None  # f"rule {name} failed'),
    ("if done >= n:", "if done > n:"),
    ("now - a.at < seconds", "now - a.at > seconds"),
    ("and a.executed", "and True"),
    ("if holder is not None and holder != req.incident:", "if False:"),
    ("if not t.replicas.min <= n <= t.replicas.max:", "if not n <= t.replicas.max:"),
    (
        "return today in w.days and w.start <= hhmm < w.end",
        "return today in w.days and w.start <= hhmm <= w.end",
    ),
    (
        "yesterday in w.days and hhmm < w.end",
        "today in w.days and hhmm < w.end",
    ),
    ("if spec.targets is not None and req.target not in spec.targets:", "if False:"),
]


def _load_engine(source):
    mod = types.ModuleType("watchstander._rules_mutant")
    mod.__package__ = "watchstander"
    sys.modules[mod.__name__] = mod
    try:
        exec(compile(source, mod.__name__, "exec"), mod.__dict__)
    finally:
        del sys.modules[mod.__name__]
    return mod


def _engine_behaves(mod) -> bool:
    """A compact restatement of the rules above, run against a (possibly mutated) engine."""
    try:
        P = mod.Policy

        def pol(scope=SCOPE, *extra, ts=MONDAY_10_UTC):
            return P.builder(scope).add(*extra).build(clock=clock_at(ts))

        @mod.rule("allow")
        def allow(req):
            return "allow", "x"

        @mod.rule("boom")
        def boom(req):
            raise RuntimeError

        @mod.rule("ask")
        def ask(req):
            return "needs-approval", "x"

        checks = [
            pol(SCOPE, allow).decide("scale-deployment", "api", "approve-all").decision == "deny",
            pol(SCOPE, boom).decide("rollout-restart", "api", "auto-tier1").decision == "deny",
            pol(SCOPE, ask).decide("rollout-restart", "api", "auto-tier1").decision
            == "needs-approval",
        ]
        h = mod.ActionHistory(clock=clock_at(MONDAY_10_UTC - 1000))
        h.finish("inc-1", "rollout-restart", "worker", executed=True)
        checks.append(
            pol()
            .decide("rollout-restart", "api", "auto-tier1", incident="inc-1", history=h)
            .decision
            == "allow"
        )
        h.finish("inc-1", "rollout-restart", "worker", executed=True)
        checks.append(
            pol()
            .decide("rollout-restart", "api", "auto-tier1", incident="inc-1", history=h)
            .decision
            == "deny"
        )
        h2 = mod.ActionHistory(clock=clock_at(MONDAY_10_UTC - 100))
        h2.finish("i", "rollout-restart", "api", executed=True)
        checks.append(
            pol().decide("rollout-restart", "api", "auto-tier1", incident="j", history=h2).decision
            == "deny"
        )
        checks.append(
            pol()
            .decide("rollout-restart", "worker", "auto-tier1", incident="j", history=h2)
            .decision
            == "allow"
        )
        h3 = mod.ActionHistory(clock=clock_at(MONDAY_10_UTC - 100))
        h3.finish("i", "rollout-restart", "api", executed=False)
        checks.append(
            pol().decide("rollout-restart", "api", "auto-tier1", incident="j", history=h3).decision
            == "allow"
        )
        h4 = mod.ActionHistory()
        h4.claim("api", "i")
        checks.append(
            pol().decide("rollout-restart", "api", "auto-tier1", incident="j", history=h4).decision
            == "deny"
        )
        checks.append(
            pol().decide("scale-deployment", "api", "auto-tier1", params={"replicas": 1}).decision
            == "deny"
        )
        w = FreezeWindow(start="09:00", end="10:00")
        checks.append(mod.in_window(w, datetime.fromtimestamp(MONDAY_10_UTC, UTC)) is False)
        overnight = FreezeWindow(days=("fri",), start="22:00", end="06:00")
        sat_02 = datetime(2026, 4, 18, 2, 0, tzinfo=UTC)  # Saturday 02:00 UTC after Friday freeze
        checks.append(mod.in_window(overnight, sat_02) is True)
        s = parse_scope(
            {
                **_raw(SCOPE),
                "policy": {"rules": [{"name": "r", "targets": ["worker"], "then": "deny"}]},
            }
        )
        checks.append(pol(s).decide("rollout-restart", "api", "auto-tier1").decision == "allow")
        return all(checks)
    except Exception:
        return False


def test_the_real_engine_behaves():
    assert _engine_behaves(rules_module)


@pytest.mark.parametrize("old,new", ENGINE_MUTANTS, ids=[m[1][:40] for m in ENGINE_MUTANTS])
def test_every_engine_mutant_is_caught(old, new):
    assert old in ENGINE, f"mutation target vanished from rules.py: {old!r}"
    assert not _engine_behaves(_load_engine(ENGINE.replace(old, new, 1)))


def test_verdict_type_is_shared():
    assert rules_module.Verdict is Verdict
