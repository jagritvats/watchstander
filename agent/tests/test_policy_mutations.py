"""Mutation check for the policy: each plausible one-token bug must be caught by the table.

The policy is the agent's only safety guard, so "the tests pass" is not enough; the tests must
also fail when the guard is wrong. Each mutant below is a small edit to policy.py's source. The
spec (`expected`) is an independent restatement of the rules; a mutant that agrees with it on
every input would mean the tests cannot see that bug.
"""

import inspect
import itertools
import sys
import types

import pytest
from watchstander import policy

SOURCE = inspect.getsource(policy)
MODES = ("read-only", "approve-all", "auto-tier1", "auto-tier-1")
EXECUTABLE = (None, frozenset({"rollout-restart", "scale-deployment"}))
KINDS = [*policy.CATALOG, "unknown-kind"]
TARGETS = [*sorted(policy.TARGETS), "postgres", "kafka", None]


def expected(kind, target, mode, executable=None):
    tier = {
        "rollout-restart": 1,
        "rollback-deployment": 1,
        "replay-dlq": 1,
        "scale-deployment": 2,
        "set-config": 2,
    }.get(kind)
    apps = {
        "ledger-service",
        "settlement-worker",
        "pricing-api",
        "redis-proxy",
        "postgres-proxy",
        "loadgen",
        "loadgen-spike",
    }
    if tier is None or target not in apps or mode == "read-only":
        return "deny"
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
    ('if mode == "read-only":', 'if mode != "read-only":'),
    ('if mode == "read-only":', "if False:"),
    ('if mode == "auto-tier1" and tier == 1:', 'if mode == "auto-tier1" and tier <= 2:'),
    ('if mode == "auto-tier1" and tier == 1:', 'if mode != "read-only" and tier == 1:'),
    ("if target not in TARGETS:", "if False:"),
    ("if tier is None:", "if False:"),
    ('"purge-topic": 3,', '"purge-topic": 1,'),
    ('"scale-deployment": 2,', '"scale-deployment": 1,'),
    ('        "pricing-api",\n', '        "pricing-api",\n        "postgres",\n'),
    ("if mode not in MODES:", "if False:"),
    ("if executable is not None and kind not in executable:", "if False:"),
    ("if executable is not None and kind not in executable:", "if executable is None:"),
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
    for kind, target, mode, ex in itertools.product(KINDS, TARGETS, MODES, EXECUTABLE):
        try:
            got = mod.decide(kind, target, mode, ex).decision
        except Exception:  # a guard that crashes is caught too
            return False
        if got != expected(kind, target, mode, ex):
            return False
    return True


def test_the_real_policy_matches_the_spec():
    assert agrees_with_spec(policy)


@pytest.mark.parametrize("old,new", MUTANTS, ids=[m[1].strip()[:40] for m in MUTANTS])
def test_every_mutant_is_caught(old, new):
    assert old in SOURCE, f"mutation target vanished from policy.py: {old!r}"
    assert not agrees_with_spec(load(SOURCE.replace(old, new, 1))), f"mutant survived: {new!r}"
