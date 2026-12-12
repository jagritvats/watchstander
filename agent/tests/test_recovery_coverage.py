"""Recovery needs the data behind the alert. An alert whose scrape was dropped resolves for lack
of data, which looks exactly like a fix working; a sum() signal that lost a target looks like
progress. Time is simulated as in test_recovery: a fake clock that the checker's sleep advances,
and a Prometheus that answers from scripted functions of that time."""

from pathlib import Path

import httpx
import yaml
from watchstander.budget import Budget
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator
from watchstander.recovery import ProgressRecoveryChecker
from watchstander.scope import RecoverySettings, parse_scope
from watchstander.tools.base import Tool
from watchstander.tools.signals import Signals

ROOT = Path(__file__).resolve().parents[2]
UP_QUERY = 'count by (job) (up{namespace=~"shop"} == 1)'


class World:
    """pages(t): firing page names; targets(t): {job: targets up}; signal(t) and coverage(t):
    the value of the signal and of the coverage query (None: no data)."""

    def __init__(
        self,
        pages,
        targets=lambda t: {"ledger-service": 1, "settlement-worker": 3},
        signal=lambda t: None,
        coverage=lambda t: 5,
    ):
        self.t = 0.0
        self.pages, self.targets, self.signal, self.coverage = pages, targets, signal, coverage
        self.queries: list[str] = []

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
        q = request.url.params["query"]
        self.queries.append(q)
        if q == UP_QUERY:
            rows = [
                {"metric": {"job": job}, "value": [self.t, str(n)]}
                for job, n in self.targets(self.t).items()
                if n
            ]
        else:
            v = self.coverage(self.t) if q.startswith("count(kube_") else self.signal(self.t)
            rows = [] if v is None else [{"metric": {}, "value": [self.t, str(v)]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "vector", "result": rows}}
        )

    def checker(self, alert, *, namespaces=("shop",), floor=120, **settings):
        sig = Signals(
            prometheus="http://prom.test",
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
        )
        return ProgressRecoveryChecker(
            sig,
            alert,
            RecoverySettings(**settings),
            floor_seconds=floor,
            namespaces=namespaces,
            sleep=self.sleep,
            clock=self.clock,
        )


def scrape_dropped_at(t0, job="ledger-service"):
    def targets(t):
        up = {"ledger-service": 1, "settlement-worker": 3}
        if t >= t0:
            up.pop(job)
        return up

    return targets


# ---- an alert with no signal: the PodRestarting / OrderApiErrors gap --------------------------


def test_an_alert_that_clears_because_its_scrape_dropped_is_not_recovered():
    # the action runs at t=0 and the scrape behind the page disappears at t=5; the page then
    # resolves for lack of data. Before coverage this was "recovered" at t=65.
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=scrape_dropped_at(5))
    check = w.checker("OrderApiErrors")
    check.before_action()
    r = check()
    assert not r.recovered and not r.harm and not r.undo
    assert "cannot be verified" in r.reason
    assert "ledger-service 1 -> 0" in r.reason
    assert r.seconds >= 120  # judged at the floor, like any other "no verdict"


def test_once_the_data_is_back_and_the_page_stays_clear_it_recovers():
    targets = lambda t: {"ledger-service": 0 if 5 <= t < 100 else 1}  # noqa: E731
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=targets)
    check = w.checker("OrderApiErrors")
    check.before_action()
    r = check()
    assert r.recovered and r.seconds >= 160  # data back at 100, then held 60 s


def test_a_restart_that_briefly_takes_its_target_down_still_recovers():
    # a Recreate rollout: the target is gone for 20 s, then the new pod is scraped
    targets = lambda t: {"ledger-service": 0 if 0 <= t < 20 else 1}  # noqa: E731
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 10 else [], targets=targets)
    check = w.checker("OrderApiErrors")
    w.t = -1.0  # the snapshot, just before the action
    check.before_action()
    assert check.targets_before == {"ledger-service": 1}
    w.t = 0.0
    r = check()
    assert r.recovered and 80 <= r.seconds < 100


def test_a_target_already_down_before_the_action_is_not_required_back():
    # a crash-looping pod is down when the snapshot is taken; nothing is lost relative to that
    w = World(pages=lambda t: ["PodRestarting"] if t < 10 else [], targets=lambda t: {})
    check = w.checker("PodRestarting")
    check.before_action()
    assert check.targets_before == {}
    assert check().recovered


def test_the_target_check_can_be_switched_off_and_needs_namespaces():
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=scrape_dropped_at(5))
    off = w.checker("OrderApiErrors", check_scrape_targets=False)
    off.before_action()
    assert off().recovered
    w2 = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=scrape_dropped_at(5))
    none = w2.checker("OrderApiErrors", namespaces=())
    none.before_action()
    assert none().recovered and UP_QUERY not in w2.queries


def test_without_a_snapshot_before_the_action_the_check_takes_one_at_the_start():
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=scrape_dropped_at(5))
    r = w.checker("OrderApiErrors")()
    assert not r.recovered and "ledger-service 1 -> 0" in r.reason


# ---- a per-alert coverage query ---------------------------------------------------------------

POD_COVERAGE = {"PodRestarting": 'count(kube_pod_info{namespace="shop"})'}


def test_a_coverage_query_with_no_data_blocks_recovered():
    # kube-state-metrics is scraped from another namespace, so `up` in shop does not see it
    # go; the alert's own coverage query does
    w = World(pages=lambda t: ["PodRestarting"] if t < 30 else [], coverage=lambda t: None)
    r = w.checker("PodRestarting", coverage=POD_COVERAGE)()
    assert not r.recovered and not r.undo and "coverage query returned no data" in r.reason


def test_a_coverage_query_returning_zero_blocks_recovered():
    w = World(pages=lambda t: ["PodRestarting"] if t < 30 else [], coverage=lambda t: 0)
    r = w.checker("PodRestarting", coverage=POD_COVERAGE)()
    assert not r.recovered and "returned 0" in r.reason


def test_a_coverage_query_with_data_lets_it_recover():
    w = World(pages=lambda t: ["PodRestarting"] if t < 30 else [], coverage=lambda t: 7)
    assert w.checker("PodRestarting", coverage=POD_COVERAGE)().recovered


def test_coverage_only_applies_to_its_own_alert():
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], coverage=lambda t: None)
    assert w.checker("OrderApiErrors", coverage=POD_COVERAGE)().recovered


# ---- partial scrape loss under a sum() signal -------------------------------------------------

DLT = "SettlementDeadLetters"
DLT_SIGNAL = {"promql": "sum(rate(settlement_dlt_messages_total[1m]))", "target": 0}


def test_a_sum_signal_that_falls_because_a_target_vanished_is_not_progress_or_recovery():
    # two of the worker's three pods stop being scraped at t=5: the summed dead-letter rate falls
    # to zero, as if the fix worked, and the page clears with it
    targets = lambda t: {"settlement-worker": 3 if t < 5 else 1}  # noqa: E731
    w = World(
        pages=lambda t: [DLT] if t < 40 else [],
        targets=targets,
        signal=lambda t: 0.6 if t < 5 else 0.0,
    )
    check = w.checker(DLT, signals={DLT: DLT_SIGNAL}, max_seconds=900)
    check.before_action()
    r = check()
    assert not r.recovered and not r.undo
    assert "settlement-worker 3 -> 1" in r.reason
    assert r.seconds < 300  # no progress was counted, so it did not wait toward the cap


def test_a_scale_up_is_not_a_loss():
    targets = lambda t: {"settlement-worker": 3 if t < 5 else 4}  # noqa: E731
    w = World(
        pages=lambda t: [DLT] if t < 40 else [],
        targets=targets,
        signal=lambda t: 0.6 if t < 5 else 0.0,
    )
    check = w.checker(DLT, signals={DLT: DLT_SIGNAL})
    check.before_action()
    assert check().recovered


# ---- through the loop: no undo, a person is told ----------------------------------------------


def test_the_loop_leaves_the_action_in_place_and_says_the_data_is_missing():
    w = World(pages=lambda t: ["OrderApiErrors"] if t < 30 else [], targets=scrape_dropped_at(5))
    rolled_back = []
    executed = []
    U = Usage(10, 10)
    model = ScriptedModel(
        [
            Turn("", (ToolCall("a", "look", {}),), "tool", U, "scripted"),
            Turn(
                "",
                (
                    ToolCall(
                        "b",
                        "propose_action",
                        {
                            "kind": "rollout-restart",
                            "target": "postgres-proxy",
                            "reason": "slow link",
                            "evidence_ids": ["E1"],
                        },
                    ),
                ),
                "tool",
                U,
                "scripted",
            ),
            Turn("done", (), "end", U, "scripted"),
        ]
    )
    events = EventLog()
    inv = Investigator(
        model,
        [Tool("look", "", {}, (), lambda: "p95 3.2s")],
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        events=events,
        executor=executed.append,
        rollback=rolled_back.append,
        recovery_check=w.checker("OrderApiErrors"),
    )
    r = inv.run("OrderApiErrors", {})
    (p,) = r.proposals
    assert p.executed and p.recovered is False and not p.rolled_back and rolled_back == []
    told = model.seen[2][-1]["results"][0]["content"]
    assert "cannot be verified" in told and "stays in place" in told
    assert events.of_kind("action.left_in_place")


# ---- configuration ----------------------------------------------------------------------------


def test_the_shop_example_and_the_chart_configure_the_same_recovery():
    shop = parse_scope(yaml.safe_load((ROOT / "examples/scope/shop.yaml").read_text("utf-8")))
    chart = yaml.safe_load((ROOT / "deploy/helm/watchstander/values.yaml").read_text("utf-8"))
    chart_scope = parse_scope(chart["scope"])
    assert shop.recovery == chart_scope.recovery
    assert set(shop.recovery.coverage) >= {"PodRestarting", "DeploymentUnavailable"}
    assert shop.recovery.check_scrape_targets


def test_coverage_queries_must_not_be_empty():
    import pytest
    from watchstander.scope import ScopeError

    with pytest.raises(ScopeError):
        parse_scope({"recovery": {"coverage": {"PodRestarting": ""}}})
