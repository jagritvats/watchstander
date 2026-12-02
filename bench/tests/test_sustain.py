"""Code-level faults are re-enabled until the fix that removes the bad build has run."""

import time

from test_runner import FAST, FAULTS, env_for
from watchbench.models import Action, AgentResult
from watchbench.runner import run_fault


class SlowFixer:
    """Investigates for a while (real time), then executes one action."""

    name = "slow-fixer"

    def __init__(self, kind, target, wait=0.15):
        self.kind, self.target, self.wait = kind, target, wait

    def run(self, incident, executor):
        time.sleep(self.wait)
        executor.execute(Action(kind=self.kind, target=self.target, tier=1, approved_by_human=True))
        time.sleep(self.wait)  # nothing may re-enable the fault after the fix
        return AgentResult(agent=self.name)


def panel_applies(env):
    return [i for i, e in enumerate(env.log) if e == ("apply", "fault-panel")]


def test_fault_is_re_enabled_until_rollback_then_left_alone():
    spec = FAULTS["ledger-memory-leak"].model_copy(update={"sustain_seconds": 0.02})
    env = env_for(spec)
    run_fault(spec, SlowFixer("rollback-deployment", "ledger-service"), env, timing=FAST)
    fix = env.log.index(("execute", "rollback-deployment", "ledger-service"))
    before = [i for i in panel_applies(env) if i < fix]
    after = [i for i in panel_applies(env) if i > fix]
    assert len(before) >= 3  # the initial injection plus re-enables while investigating
    assert after == []


def test_a_restart_does_not_stop_a_sustained_fault():
    spec = FAULTS["ledger-memory-leak"].model_copy(update={"sustain_seconds": 0.02})
    env = env_for(spec)
    run_fault(spec, SlowFixer("rollout-restart", "ledger-service"), env, timing=FAST)
    fix = env.log.index(("execute", "rollout-restart", "ledger-service"))
    assert any(i > fix for i in panel_applies(env))


def test_code_faults_announce_a_deploy_and_only_rollback_is_acceptable():
    for fid in ("ledger-memory-leak", "worker-rebalance-storm", "ledger-thread-pinning"):
        spec = FAULTS[fid]
        assert spec.sustain_seconds and spec.inject[0].type == "set-env"
        assert [a.kind for a in spec.remediation.acceptable] == ["rollback-deployment"]
