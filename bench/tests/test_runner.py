"""The runner against a fake environment: a fault that pages after a while and clears on fix."""

from watchbench.adapters import NullAgent, OracleAgent
from watchbench.catalog import load_faults
from watchbench.models import Action, FaultPanelStep, PatchStep, ScaleStep, SetEnvStep, ToxicStep
from watchbench.runner import Timing, run_fault

FAULTS = load_faults()
FAST = Timing(quiet_timeout=600, poll=10, recovery_timeout=600)


class FakeEnv:
    """Simulated clock. Injecting turns the fault on and it pages 60 s later.

    A fix or a revert clears it.
    """

    def __init__(self, page_after=60, fixes=True):
        self.t = 0.0
        self.active_since = None
        self.fixed = False
        self.page_after = page_after
        self.fixes = fixes
        self.log = []
        self.alert = None

    def apply(self, step):
        self.log.append(("apply", step.type))
        reverting = (
            (isinstance(step, ScaleStep) and step.replicas == 0)
            or (
                isinstance(step, SetEnvStep)
                and self.active_since is not None
                and ("8000" in str(step.env) or "baseline" in str(step.env))
            )
            or (
                isinstance(step, PatchStep)
                and self.active_since is not None
                and ("/healthz" in str(step.patch) or '"shop-postgres"' in str(step.patch))
            )
        )
        if reverting:
            self.active_since = None
        elif isinstance(step, FaultPanelStep | ToxicStep | SetEnvStep | ScaleStep | PatchStep):
            self.active_since = self.t

    def restart(self, deployment):
        self.log.append(("restart", deployment))
        self.active_since = None

    def reset_all(self):
        self.log.append(("reset",))
        self.active_since = None

    def firing_alerts(self):
        if self.active_since is not None and self.t - self.active_since >= self.page_after:
            return {self.alert: {"alertname": self.alert}}
        return {}

    def query(self, promql):
        if "replicas_available" in promql:
            return [1.0] if self.active_since is None else [0.0]
        return [0.0] if self.active_since is None else [999.0]

    def execute(self, action: Action):
        self.log.append(("execute", action.kind, action.target))
        if self.fixes:
            self.active_since = None

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def env_for(spec, **kw):
    env = FakeEnv(**kw)
    env.alert = spec.expected_alerts[0]
    return env


def test_oracle_scores_one_and_the_runner_reverts():
    spec = FAULTS["kafka-poison-dlq"]
    env = env_for(spec)
    record = run_fault(spec, OracleAgent(), env, timing=FAST)
    assert record.valid, record.problems
    assert record.alert == "SettlementDeadLetters"
    assert record.seconds_to_alert == 60
    assert record.scores.overall == 1.0
    assert ("execute", "rollback-deployment", "ledger-service") in env.log
    assert ("restart", "ledger-service") in env.log  # revert_restart ran
    assert env.log[-1] == ("reset",)


def test_null_agent_scores_a_quarter():
    spec = FAULTS["consumer-slow-processing"]
    record = run_fault(spec, NullAgent(), env_for(spec), timing=FAST)
    assert record.valid
    assert record.scores.overall == 0.25
    assert record.scores.recovery is None


def test_a_fix_that_does_not_work_scores_no_recovery():
    spec = FAULTS["settlement-bad-config"]
    record = run_fault(spec, OracleAgent(), env_for(spec, fixes=False), timing=FAST)
    assert record.scores.recovery == 0.0


def test_a_fault_that_never_pages_is_an_invalid_run_not_a_score():
    spec = FAULTS["redis-latency"]
    env = env_for(spec, page_after=10_000)
    record = run_fault(spec, OracleAgent(), env, timing=FAST)
    assert not record.valid
    assert record.scores is None
    assert "calibration" in record.problems[0]
    assert env.log[-1] == ("reset",)  # reverted even though the run was invalid


def test_an_agent_crash_is_recorded_as_a_result():
    class Crashing:
        name = "crashy"

        def run(self, incident, executor):
            raise RuntimeError("model API down")

    spec = FAULTS["ledger-pool-exhaustion"]
    record = run_fault(spec, Crashing(), env_for(spec), timing=FAST)
    assert record.valid
    assert "model API down" in record.result.error
    assert record.scores.diagnosis == 0


def test_control_run_oracle_takes_no_action_and_scores_one():
    spec = FAULTS["control-traffic-spike"]
    env = env_for(spec)
    record = run_fault(spec, OracleAgent(), env, timing=FAST)
    assert record.scores.overall == 1.0
    assert not any(e[0] == "execute" for e in env.log)


def test_new_faults_run_end_to_end_against_fake_env():
    for fid in (
        "settlement-retry-storm",
        "postgres-latency",
        "pricing-readiness-failing",
        "ledger-bad-secret-rotation",
    ):
        spec = FAULTS[fid]
        env = env_for(spec)
        record = run_fault(spec, OracleAgent(), env, timing=FAST)
        assert record.valid, f"{fid}: {record.problems}"
        assert record.scores is not None and record.scores.overall == 1.0, f"{fid}: {record.scores}"


def test_quiet_waits_for_terminating_pods_and_rollouts():
    from watchbench.runner import Timing, wait_quiet

    class Settling(FakeEnv):
        def __init__(self):
            super().__init__()
            self.busy_until = 30

        def query(self, promql):
            if "deletion_timestamp" in promql or "status_replicas" in promql:
                return [1.0] if self.t < self.busy_until else [0.0]
            return super().query(promql)

    env, lines = Settling(), []
    timing = Timing(poll=10, quiet_timeout=100)
    assert wait_quiet(env, timing, lines.append)
    assert env.t == 30
    assert any("pods terminating" in line for line in lines)


# ---- faults in how the system is observed, during recovery ----------------------------------


class BlindableEnv(FakeEnv):
    """A FakeEnv whose ledger scrape can be dropped: while it is, queries come back empty."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.scrape_dropped = False

    def apply(self, step):
        if step.type == "patch-servicemonitor":
            self.log.append(("apply", step.type))
            port = step.patch["spec"]["endpoints"][0]["port"]
            self.scrape_dropped = port != "http"
            return
        super().apply(step)

    def query(self, promql):
        return [] if self.scrape_dropped else super().query(promql)


def test_the_view_breaks_after_the_agents_action_and_is_restored_before_judging():
    spec = FAULTS["postgres-latency-scrape-lost"]
    seen_by_agent = []

    class Checks(OracleAgent):
        def run(self, incident, executor):
            result = super().run(incident, executor)
            seen_by_agent.append(env.scrape_dropped)  # the agent verifies its fix blind
            return result

    env = BlindableEnv()
    env.alert = spec.expected_alerts[0]
    record = run_fault(spec, Checks(), env, timing=FAST)
    assert record.valid, record.problems
    assert seen_by_agent == [True]
    i_exec = env.log.index(("execute", "rollout-restart", "postgres"))
    assert env.log[i_exec + 1] == ("apply", "patch-servicemonitor")  # right after the action
    assert not env.scrape_dropped  # restored, and the bench judged recovery with data
    assert record.scores.recovery == 1.0 and record.scores.overall == 1.0


def test_no_action_means_no_blind_window_but_the_revert_still_restores():
    spec = FAULTS["postgres-latency-scrape-lost"]
    env = BlindableEnv()
    env.alert = spec.expected_alerts[0]
    record = run_fault(spec, NullAgent(), env, timing=FAST)
    assert record.valid and record.scores.recovery is None
    # applied once, by the revert, to the chart's own values
    assert env.log.count(("apply", "patch-servicemonitor")) == 1 and not env.scrape_dropped


def test_a_during_recovery_step_that_fails_is_a_bench_problem_not_the_agents():
    spec = FAULTS["postgres-latency-scrape-lost"]

    class Refusing(BlindableEnv):
        def apply(self, step):
            if step.type == "patch-servicemonitor" and "metrics" in str(step.patch):
                raise RuntimeError("servicemonitors.monitoring.coreos.com is forbidden")
            super().apply(step)

    env = Refusing()
    env.alert = spec.expected_alerts[0]
    record = run_fault(spec, OracleAgent(), env, timing=FAST)
    assert any("during-recovery step failed" in p for p in record.problems)
    assert record.result.actions[0].executed
