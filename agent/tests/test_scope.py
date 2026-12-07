"""The scope file: the default reproduces the built-in behaviour, and no file can widen a
ceiling."""

import itertools
from pathlib import Path

import pytest
from watchstander.policy import CATALOG, MODES, TARGETS, decide
from watchstander.scope import DEFAULT_SCOPE, ScopeError, load_scope, narrower, parse_scope
from watchstander.tools.kube import KINDS

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "scope"


def test_the_default_scope_is_the_built_in_behaviour():
    s = DEFAULT_SCOPE
    assert set(s.target_names) == TARGETS
    assert (s.namespace, s.mode) == ("shop", "approve-all")
    assert s.read.kinds == KINDS
    assert s.policy.limits.max_actions_per_incident is None
    assert s.policy.limits.cooldown_seconds == 0
    assert parse_scope({}) == DEFAULT_SCOPE
    for kind, target, mode in itertools.product(CATALOG, [*TARGETS, "x", None], MODES):
        assert decide(kind, target, mode) == decide(kind, target, mode, scope=parse_scope({}))


@pytest.mark.parametrize(
    "raw,message",
    [
        ({"kinds": {"purge-topic": {"enabled": True}}}, "tier-3 kinds cannot be enabled"),
        ({"kinds": {"scale-deployment": {"tier": 1}}}, "below its built-in tier"),
        ({"kinds": {"kubectl-exec": {}}}, "unknown action kind"),
        ({"targets": [{"name": "a", "actions": ["delete-pvc"]}]}, "can never be allowed"),
        ({"targets": [{"name": "a", "actions": ["teleport"]}]}, "unknown action kind"),
        ({"targets": [{"name": "a"}, {"name": "a"}]}, "listed twice"),
        ({"targets": [{"name": "Bad_Name"}]}, "not a valid Kubernetes name"),
        ({"targets": [{"name": "a", "mode": "yolo"}]}, "targets.0.mode"),
        ({"targets": [{"name": "a", "replicas": {"min": 5, "max": 2}}]}, "above replicas.max"),
        ({"targets": [{"name": "a", "replicas": {"max": 500}}]}, "less than or equal to 50"),
        ({"read": {"kinds": ["secrets"]}}, "secrets are never readable"),
        ({"read": {"kinds": ["nodes"]}}, "not a readable kind"),
        ({"mode": "auto-everything"}, "mode"),
        ({"mod": "auto-tier1"}, "Extra inputs are not permitted"),
        ({"policy": {"plugins": ["no_colon"]}}, "module:attr"),
        ({"policy": {"freeze": [{"start": "25:00"}]}}, "HH:MM"),
        ({"policy": {"freeze": [{"timezone": "Mars/Olympus"}]}}, "unknown timezone"),
        ({"policy": {"rules": [{"name": "r", "min_tier": 3}]}}, "min_tier"),
        ({"namespace": "Shop!"}, "not a valid Kubernetes name"),
        ({"version": 2}, "version"),
    ],
)
def test_a_scope_cannot_widen_a_ceiling_and_says_which_setting(raw, message):
    with pytest.raises(ScopeError) as e:
        parse_scope(raw)
    assert message in str(e.value)


def test_narrower_never_returns_a_more_permissive_mode():
    rank = {m: i for i, m in enumerate(MODES)}
    for mode, override in itertools.product(MODES, [*MODES, None]):
        got = narrower(mode, override)
        assert rank[got] <= rank[mode]
        if override is not None:
            assert rank[got] <= rank[override]
    assert narrower("typo", "auto-tier1") == "typo"  # stays unknown, so the policy denies


def test_proposable_kinds_follow_the_scope_and_the_executor():
    s = parse_scope(
        {
            "kinds": {"set-config": {"enabled": False}},
            "targets": [{"name": "a", "actions": ["rollout-restart"]}, {"name": "b"}],
        }
    )
    assert "set-config" not in s.proposable()
    assert s.proposable(frozenset({"rollout-restart"})) == ("rollout-restart",)
    only_a = parse_scope({"targets": [{"name": "a", "actions": ["rollout-restart"]}]})
    assert only_a.proposable() == ("rollout-restart",)


def test_load_scope_from_a_file_from_the_environment_and_errors(tmp_path, monkeypatch):
    f = tmp_path / "s.yaml"
    f.write_text("namespace: payments\ntargets: [{name: api}]\n", encoding="utf-8")
    assert load_scope(f).namespace == "payments"
    monkeypatch.setenv("WATCHSTANDER_CONFIG", str(f))
    assert load_scope().target_names == ("api",)
    monkeypatch.delenv("WATCHSTANDER_CONFIG")
    assert load_scope() is DEFAULT_SCOPE
    with pytest.raises(ScopeError, match="cannot read"):
        load_scope(tmp_path / "missing.yaml")
    (tmp_path / "bad.yaml").write_text("targets: [", encoding="utf-8")
    with pytest.raises(ScopeError, match="not valid YAML"):
        load_scope(tmp_path / "bad.yaml")
    (tmp_path / "list.yaml").write_text("- a\n", encoding="utf-8")
    with pytest.raises(ScopeError, match="must be a mapping"):
        load_scope(tmp_path / "list.yaml")


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.yaml")), ids=lambda p: p.name)
def test_every_example_scope_loads(path):
    from watchstander.rules import Policy

    scope = load_scope(path)
    assert scope.targets
    Policy.from_scope(scope)  # plugins referenced by examples must import


def test_examples_exist():
    assert len(list(EXAMPLES.glob("*.yaml"))) >= 3
