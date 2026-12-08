"""Time spent waiting on people and on the cluster: what changes during it, and who pays for it."""

from watchstander.budget import Budget, BudgetExceeded
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.rules import ActionHistory, Policy
from watchstander.scope import parse_scope
from watchstander.tools.base import Tool

U = Usage(10, 10)


def _turns(kind="rollout-restart", target="settlement-worker"):
    args = {"kind": kind, "target": target, "reason": "r", "evidence_ids": ["E1"]}
    return [
        Turn("", (ToolCall("c0", "q", {}),), "tool", U, "s"),
        Turn("", (ToolCall("c1", "propose_action", args),), "tool", U, "s"),
        Turn("done", (), "end", U, "s"),
    ]


def test_an_approval_is_judged_again_against_what_happened_while_it_waited():
    scope = parse_scope({"policy": {"limits": {"cooldown_seconds": 600}}})
    history = ActionHistory()
    executed = []

    def approver(p):
        # while this incident waited, another one restarted the same target
        assert history.claim("settlement-worker", "inc-A")
        history.finish("inc-A", "rollout-restart", "settlement-worker", executed=True)
        return True

    model = ScriptedModel(_turns())
    r = Investigator(
        model,
        [Tool("q", "", {}, (), lambda: "x")],
        budget=Budget(max_micros=10**9),
        mode="approve-all",
        events=EventLog(),
        executor=executed.append,
        approver=approver,
        scope=scope,
        policy=Policy.from_scope(scope),
        history=history,
        incident_id="inc-B",
    ).run("Page", {})
    p = r.proposals[0]
    assert executed == [] and not p.executed and p.approved_by_human
    assert p.decision == "deny" and p.policy_reason.startswith("after approval:")
    assert "approved, but after approval" in model.seen[2][-1]["results"][0]["content"]


def test_an_approval_with_nothing_changed_still_runs():
    executed = []
    Investigator(
        ScriptedModel(_turns()),
        [Tool("q", "", {}, (), lambda: "x")],
        budget=Budget(max_micros=10**9),
        mode="approve-all",
        events=EventLog(),
        executor=executed.append,
        approver=lambda p: True,
    ).run("Page", {})
    assert len(executed) == 1


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_waiting_for_a_person_or_a_rollout_does_not_spend_the_wall_clock():
    clock = Clock()
    budget = Budget(max_micros=10**9, max_wall_s=900, clock=clock)

    def slow_human(p):
        clock.t += 540  # nine minutes to answer
        return True

    def slow_rollout_and_check(p):
        clock.t += 400

    events = EventLog()
    model = ScriptedModel(_turns())
    r = Investigator(
        model,
        [Tool("q", "", {}, (), lambda: "x")],
        budget=budget,
        mode="approve-all",
        events=events,
        executor=lambda p: None,
        approver=slow_human,
        recovery_check=lambda p: slow_rollout_and_check(p) or True,
    ).run("Page", {})
    assert r.stopped_by != "budget:wall"
    assert budget.paused_s == 940 and budget.elapsed_s < 10
    # the model read the outcome of its action
    assert "recovery verified" in model.seen[2][-1]["results"][0]["content"]


def test_the_wall_clock_still_caps_the_agent_s_own_time():
    clock = Clock()
    budget = Budget(max_micros=10**9, max_wall_s=900, clock=clock)
    with budget.paused():
        clock.t += 5000
    clock.t += 901
    try:
        budget.check()
    except BudgetExceeded as e:
        assert e.cap == "wall"
    else:
        raise AssertionError("the agent's own 901 s should exceed the 900 s cap")
