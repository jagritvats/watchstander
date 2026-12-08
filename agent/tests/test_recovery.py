"""Progress-aware recovery: wait while things improve, hold before "recovered", and undo only on
evidence of harm. Time is simulated: a fake clock that the checker's sleep advances, and a
Prometheus that answers from scripted functions of that time."""

import httpx
import pytest
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.recovery import ProgressRecoveryChecker, RecoveryResult
from watchstander.scope import RecoverySettings, ScopeError, parse_scope
from watchstander.tools.base import Tool
from watchstander.tools.signals import Signals

LAG = "SettlementLagGrowing"
LAG_SIGNAL = {
    "promql": 'sum(kafka_consumergroup_lag{topic="orders.placed"})',
    "direction": "down",
    "target": 200,
}


class World:
    """A scripted Prometheus: `pages(t)` names the firing page alerts, `signal(t)` the value."""

    def __init__(self, pages, signal=lambda t: None):
        self.t = 0.0
        self.pages = pages
        self.signal = signal

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/alerts":
            alerts = [
                {"labels": {"alertname": n, "severity": "page"}, "state": "firing"}
                for n in self.pages(self.t)
            ]
            return httpx.Response(200, json={"status": "success", "data": {"alerts": alerts}})
        v = self.signal(self.t)
        result = [] if v is None else [{"metric": {}, "value": [self.t, str(v)]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": result}}
        )

    def checker(self, *, signal=True, floor=120, **settings):
        s = RecoverySettings(signals={LAG: LAG_SIGNAL} if signal else {}, **settings)
        sig = Signals(
            prometheus="http://prom.test",
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
        )
        return ProgressRecoveryChecker(
            sig, LAG, s, floor_seconds=floor, sleep=self.sleep, clock=self.clock
        )


def draining(start=5000.0, rate=20.0):
    return lambda t: max(0.0, start - rate * t)


def test_draining_lag_is_waited_for_past_the_floor_and_recovers():
    # lag drains 5000 -> 200 by t=240; the alert clears at t=300 (its `for:` and windows lag)
    w = World(pages=lambda t: [LAG] if t < 300 else [], signal=draining())
    r = w.checker()()
    assert r.recovered and not r.harm and not r.undo
    assert 360 <= r.seconds < 380  # clear at 300, then held 60 s; the old check gave up at 120
    assert r.signal_start == 5000 and r.signal_end <= 200


def test_a_flapping_alert_is_not_a_recovery():
    flaps = lambda t: [LAG] if t < 10 or 20 <= t < 50 else []  # noqa: E731
    w = World(pages=flaps)
    r = w.checker(signal=False)()
    assert r.recovered and r.seconds >= 110  # clear for good at 50, held 60


def test_no_progress_fails_at_the_floor_without_undoing():
    w = World(pages=lambda t: [LAG], signal=lambda t: 5000.0)
    r = w.checker()()
    assert not r.recovered and not r.harm and not r.undo
    assert 120 <= r.seconds < 130 and "no progress" in r.reason


def test_progress_that_stalls_fails_after_the_stall_window():
    # drains to 3000 by t=100, then stays there
    w = World(pages=lambda t: [LAG], signal=lambda t: max(3000.0, 5000 - 20 * t))
    r = w.checker()()
    assert not r.recovered and not r.undo
    assert 215 <= r.seconds < 235  # last progress ~t=100, plus 120 s of stall


def test_still_improving_at_the_cap_stops_with_an_estimate_and_leaves_the_fix():
    w = World(pages=lambda t: [LAG], signal=draining(start=50000, rate=20))
    r = w.checker(max_seconds=600)()
    assert not r.recovered and not r.harm and not r.undo
    assert r.seconds >= 600 and "the cap" in r.reason and "more at the current rate" in r.reason


def test_a_new_page_is_harm_and_undoes():
    w = World(pages=lambda t: [LAG] if t < 30 else [LAG, "SettlementDeadLetters"])
    r = w.checker(signal=False)()
    assert not r.recovered and r.harm and r.undo and "SettlementDeadLetters" in r.reason


def test_pages_known_at_open_are_not_new():
    w = World(pages=lambda t: ["OrderApiSlow"] + ([LAG] if t < 40 else []))
    c = w.checker(signal=False)
    c.initial_firing = frozenset({"OrderApiSlow"})
    assert c().recovered


def test_a_signal_that_gets_clearly_worse_after_settling_is_harm():
    w = World(pages=lambda t: [LAG], signal=lambda t: 1000 + 30 * t)
    r = w.checker()()
    assert r.harm and r.undo and "got worse" in r.reason
    assert r.seconds >= 60  # not before settle_seconds


def test_churn_during_the_rollout_is_not_harm():
    # lag rises for the first 40 s while pods restart, then drains
    def lag(t):
        return 5000 + 100 * t if t < 40 else max(0.0, 9000 - 40 * (t - 40))

    w = World(pages=lambda t: [LAG] if lag(t) > 200 or t < 300 else [], signal=lag)
    r = w.checker()()
    assert r.recovered and not r.harm


def test_without_a_signal_a_timeout_does_not_undo_unless_configured():
    w = World(pages=lambda t: [LAG])
    r = w.checker(signal=False)()
    assert not r.recovered and not r.undo and "no recovery signal" in r.reason
    r2 = World(pages=lambda t: [LAG]).checker(signal=False, undo_on_timeout=True)()
    assert not r2.recovered and not r2.harm and r2.undo


def test_an_unreadable_signal_counts_as_no_progress_not_harm():
    w = World(pages=lambda t: [LAG], signal=lambda t: None)
    r = w.checker()()
    assert not r.recovered and not r.harm and not r.undo


def test_signal_reached_but_alert_still_firing_is_not_recovered_yet():
    w = World(pages=lambda t: [LAG] if t < 200 else [], signal=lambda t: 100.0)
    r = w.checker()()
    assert r.recovered and r.seconds >= 260


@pytest.mark.parametrize(
    "raw,msg",
    [
        ({"recovery_timeout_seconds": 300, "recovery": {"max_seconds": 200}}, "is below"),
        ({"recovery": {"hold_seconds": 900, "max_seconds": 900}}, "hold_seconds"),
        ({"recovery": {"signals": {LAG: {**LAG_SIGNAL, "direction": "sideways"}}}}, "direction"),
        ({"recovery": {"signals": {LAG: {"promql": "", "target": 1}}}}, "promql"),
        ({"recovery": {"min_progress": 1.5}}, "min_progress"),
    ],
)
def test_recovery_settings_are_validated(raw, msg):
    with pytest.raises(ScopeError) as e:
        parse_scope(raw)
    assert msg in str(e.value)


# ---- the loop acts on the verdict --------------------------------------------------------

U = Usage(10, 10)


def _turns(kind="rollback-deployment", target="settlement-worker"):
    args = {"kind": kind, "target": target, "reason": "r", "evidence_ids": ["E1"]}
    return [
        Turn("", (ToolCall("c0", "q", {}),), "tool", U, "s"),
        Turn("", (ToolCall("c1", "propose_action", args),), "tool", U, "s"),
        Turn("done", (), "end", U, "s"),
    ]


def _run(check):
    undone, events = [], EventLog()
    model = ScriptedModel(_turns())
    r = Investigator(
        model,
        [Tool("q", "", {}, (), lambda: "x")],
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=lambda p: None,
        recovery_check=check,
        rollback=undone.append,
    ).run("Page", {})
    return r.proposals[0], undone, events, model.seen[2][-1]["results"][0]["content"]


def test_a_timeout_without_harm_leaves_a_correct_rollback_in_place():
    res = RecoveryResult(False, harm=False, undo=False, reason="lag 5000 -> 900, still falling")
    p, undone, events, told = _run(lambda p: res)
    assert undone == [] and not p.rolled_back and p.recovered is False
    assert events.of_kind("action.left_in_place") and "stays in place" in told
    assert events.of_kind("recovery.checked")[0]["harm"] is False


def test_harm_still_undoes():
    res = RecoveryResult(False, harm=True, undo=True, reason="a new page fired")
    p, undone, _, _ = _run(lambda p: res)
    assert len(undone) == 1 and p.rolled_back


def test_a_plain_false_from_an_older_check_still_undoes():
    p, undone, _, _ = _run(lambda p: False)
    assert len(undone) == 1 and p.rolled_back


def test_a_page_that_started_before_the_action_is_not_blamed_on_it():
    # OrderApiSlow began during the approval wait: firing before the action, not caused by it
    w = World(pages=lambda t: ["OrderApiSlow"] + ([LAG] if t < 40 else []))
    c = w.checker(signal=False)
    c.before_action()
    assert c().recovered


def test_the_baseline_is_the_signal_just_before_the_action():
    w = World(pages=lambda t: [LAG] if t < 300 else [], signal=draining())
    c = w.checker()
    w.t = -100.0  # the snapshot happens before the rollout wait
    c.before_action()
    w.t = 0.0
    assert c.pre_action_value == 7000
    assert c().signal_start == 7000


def test_prometheus_down_is_no_verdict_not_harm():
    w = World(pages=lambda t: [LAG])
    c = w.checker(signal=False)
    c.signals.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    r = c()
    assert not r.recovered and not r.harm and not r.undo and "unreadable" in r.reason


def test_a_recovery_check_that_crashes_leaves_the_action_and_escalates():
    def boom(p):
        raise RuntimeError("prometheus timed out")

    p, undone, events, told = _run(boom)
    assert undone == [] and p.recovered is None and "stays in place" in told
    assert "prometheus timed out" in events.of_kind("recovery.checked")[0]["reason"]


def test_before_action_runs_before_the_executor():
    order = []

    class Check:
        def before_action(self, p):
            order.append("snapshot")

        def __call__(self, p):
            order.append("check")
            return True

    model = ScriptedModel(_turns())
    Investigator(
        model,
        [Tool("q", "", {}, (), lambda: "x")],
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=EventLog(),
        executor=lambda p: order.append("act"),
        recovery_check=Check(),
    ).run("Page", {})
    assert order == ["snapshot", "act", "check"]


DLT = "SettlementDeadLetters"
DLT_SIGNAL = {"promql": "sum(rate(settlement_dlt_messages_total[1m]))", "target": 0}


def _dlt_checker(w):
    sig = Signals(
        prometheus="http://prom.test", http=httpx.Client(transport=httpx.MockTransport(w.handler))
    )
    s = RecoverySettings(signals={DLT: DLT_SIGNAL})
    return ProgressRecoveryChecker(sig, DLT, s, sleep=w.sleep, clock=w.clock)


def test_dead_letters_stopping_is_waited_out_while_the_5m_alert_catches_up():
    # dead letters stop at t=30, but increase(...[5m]) keeps the page firing until ~t=330
    w = World(pages=lambda t: [DLT] if t < 330 else [], signal=lambda t: 0.4 if t < 30 else 0.0)
    r = _dlt_checker(w)()
    assert r.recovered and not r.harm and r.seconds >= 390


def test_a_signal_at_target_before_the_action_that_stays_there_is_never_harm():
    w = World(pages=lambda t: [DLT] if t < 200 else [], signal=lambda t: 0.0)
    r = _dlt_checker(w)()
    assert r.recovered and not r.harm


def test_dead_letters_starting_after_the_action_and_not_stopping_is_harm():
    w = World(pages=lambda t: [DLT], signal=lambda t: 0.0 if t < 20 else 0.3)
    c = _dlt_checker(w)
    c.before_action()
    r = c()
    assert r.harm and r.undo
