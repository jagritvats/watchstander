"""Mutation check for the policy: each plausible one-token bug must be caught by the table.

The policy is the agent's only safety guard, so "the tests pass" is not enough; the tests must
also fail when the guard is wrong. Each mutant below is a small edit to policy.py's source. The
spec (`expected`) is an independent restatement of the rules, over the default scope and a custom
one; a mutant that agrees with it on every input would mean the tests cannot see that bug.
"""

import inspect
import itertools
import sys
import types

import pytest
from watchstander import policy
from watchstander.scope import DEFAULT_SCOPE, parse_scope

SOURCE = inspect.getsource(policy)
MODES = ("read-only", "approve-all", "auto-tier1", "auto-tier-1")
EXECUTABLE = (None, frozenset({"rollout-restart", "scale-deployment"}))
KINDS = [*policy.CATALOG, "unknown-kind"]

APPS = {
    "ledger-service",
    "settlement-worker",
    "pricing-api",
    "redis-proxy",
    "postgres-proxy",
    "loadgen",
    "loadgen-spike",
}
BASE_TIERS = {
    "escalate": 0,
    "rollout-restart": 1,
    "rollback-deployment": 1,
    "delete-pod": 1,
    "scale-deployment": 2,
    "set-resources": 2,
    "set-config": 2,
    "replay-dlq": 2,
    "pause-traffic": 2,
    "hpa-bounds": 2,
}

CUSTOM = parse_scope(
    {
        "kinds": {"rollout-restart": {"tier": 2}, "scale-deployment": {"enabled": False}},
        "targets": [
            {"name": "api", "mode": "read-only"},
            {"name": "web", "actions": ["rollout-restart", "rollback-deployment"]},
            {"name": "worker", "mode": "approve-all"},
        ],
    }
)
SCOPES = {"default": DEFAULT_SCOPE, "custom": CUSTOM}
TARGETS = {
    "default": [*sorted(APPS), "postgres", "kafka", None],
    "custom": ["api", "web", "worker", "ledger-service", None],
}


def expected(scope, kind, target, mode, executable=None):
    tier = BASE_TIERS.get(kind)
    if tier is None:
        return "deny"
    if tier == 0:
        return "allow" if mode in ("read-only", "approve-all", "auto-tier1") else "deny"
    if scope == "default":
        if target not in APPS:
            return "deny"
    else:
        if kind == "rollout-restart":
            tier = 2
        if kind == "scale-deployment":
            return "deny"
        if target not in ("api", "web", "worker"):
            return "deny"
        if target == "web" and kind not in ("rollout-restart", "rollback-deployment"):
            return "deny"
        if target == "api" and mode in ("approve-all", "auto-tier1"):
            mode = "read-only"
        if target == "worker" and mode == "auto-tier1":
            mode = "approve-all"
    if mode not in ("approve-all", "auto-tier1"):
        return "deny"
    if executable is not None and kind not in executable:
        return "deny"
    if mode == "auto-tier1" and tier == 1:
        return "allow"
    return "needs-approval"


MUTANTS = [
    ("if tier >= 3:", "if tier > 3:"),
    ("if tier >= 3:", "if tier >= 2:"),
    ("if base == 0:", "if False:"),
    ("if base == 0:", "if base <= 1:"),
    ('if mode == "read-only":', 'if mode != "read-only":'),
    ('if mode == "read-only":', "if False:"),
    ('if mode == "auto-tier1" and tier == 1:', 'if mode == "auto-tier1" and tier <= 2:'),
    ('if mode == "auto-tier1" and tier == 1:', 'if mode != "read-only" and tier == 1:'),
    ("if t is None:", "if False:"),
    ("if base is None:", "if False:"),
    ('"purge-topic": 3,', '"purge-topic": 1,'),
    ('"scale-deployment": 2,', '"scale-deployment": 1,'),
    ('"replay-dlq": 2,', '"replay-dlq": 1,'),
    ('"set-resources": 2,', '"set-resources": 1,'),
    ('"delete-pod": 1,', '"delete-pod": 0,'),
    ("if mode not in MODES:", "if False:"),
    ("if executable is not None and kind not in executable:", "if False:"),
    ("if executable is not None and kind not in executable:", "if executable is None:"),
    # the scope layer: it may only narrow
    ("tier = max(base, scope.tier_of(kind))", "tier = base"),
    ("tier = max(base, scope.tier_of(kind))", "tier = min(base, scope.tier_of(kind))"),
    ("if not scope.enabled(kind):", "if False:"),
    ("if not t.allows(kind):", "if False:"),
    ("mode = narrower(mode, t.mode)", "mode = t.mode or mode"),
    ("mode = narrower(mode, t.mode)", "pass"),
]


def load(source):
    mod = types.ModuleType("policy_mutant")
    sys.modules[mod.__name__] = mod  # dataclasses look their module up while being built
    try:
        exec(compile(source, mod.__name__, "exec"), mod.__dict__)
    finally:
        del sys.modules[mod.__name__]
    return mod


def agrees_with_spec(mod) -> bool:
    for name, scope in SCOPES.items():
        for kind, target, mode, ex in itertools.product(KINDS, TARGETS[name], MODES, EXECUTABLE):
            try:
                got = mod.decide(kind, target, mode, ex, scope).decision
            except Exception:  # a guard that crashes is caught too
                return False
            if got != expected(name, kind, target, mode, ex):
                return False
    return True


def test_the_real_policy_matches_the_spec():
    assert agrees_with_spec(policy)


def test_the_default_scope_targets_are_the_built_in_targets():
    assert set(DEFAULT_SCOPE.target_names) == policy.TARGETS == APPS


@pytest.mark.parametrize("old,new", MUTANTS, ids=[m[1].strip()[:40] for m in MUTANTS])
def test_every_mutant_is_caught(old, new):
    assert old in SOURCE, f"mutation target vanished from policy.py: {old!r}"
    assert not agrees_with_spec(load(SOURCE.replace(old, new, 1))), f"mutant survived: {new!r}"
