"""Milestone 5: label-selector targets, multi-namespace support, and entry-point policy plugins."""

from __future__ import annotations

import importlib.metadata
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from watchstander.act import KubeExecutor, check_rbac
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator, Proposal
from watchstander.policy import decide
from watchstander.rules import Policy, Request, rule
from watchstander.scope import ScopeError, parse_scope
from watchstander.tools import read_tools
from watchstander.tools.kube import Kube

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "watchstander"


# ---- label-selector targets --------------------------------------------------------------


def test_selector_target_validation_and_policy_matching():
    with pytest.raises(ScopeError, match="exactly one"):
        parse_scope({"targets": [{}]})
    with pytest.raises(ScopeError, match="exactly one"):
        parse_scope({"targets": [{"name": "a", "selector": {"matchLabels": {"app": "a"}}}]})
    with pytest.raises(ScopeError, match="at least one label"):
        parse_scope({"targets": [{"selector": {"matchLabels": {}}}]})

    scope = parse_scope(
        {
            "mode": "auto-tier1",
            "targets": [
                {
                    "selector": {"matchLabels": {"watchstander.io/actionable": "true"}},
                    "actions": ["rollout-restart"],
                }
            ],
        }
    )
    assert decide("rollout-restart", "web", "auto-tier1", scope=scope).decision == "deny"
    assert (
        decide(
            "rollout-restart",
            "web",
            "auto-tier1",
            scope=scope,
            labels={"watchstander.io/actionable": "true"},
        ).decision
        == "allow"
    )
    assert (
        decide(
            "scale-deployment",
            "web",
            "auto-tier1",
            scope=scope,
            labels={"watchstander.io/actionable": "true"},
        ).decision
        == "deny"
    )


def test_executor_and_investigator_verify_live_labels_for_selector_targets():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "mode": "auto-tier1",
            "targets": [
                {
                    "selector": {"matchLabels": {"watchstander.io/actionable": "true"}},
                    "actions": ["rollout-restart"],
                }
            ],
            "read": {"knowledge": []},
        }
    )

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "deployment/labeled-app" in cmd:
            return (
                0,
                json.dumps({"metadata": {"labels": {"watchstander.io/actionable": "true"}}}),
                "",
            )
        if "get" in cmd and "deployment/unlabeled-app" in cmd:
            return 0, json.dumps({"metadata": {"labels": {"tier": "db"}}}), ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    with pytest.raises(PermissionError):
        ex(Proposal("rollout-restart", "unlabeled-app", "r", ("E1",), 1, "allow", "ok"))

    ex(Proposal("rollout-restart", "labeled-app", "r", ("E1",), 1, "allow", "ok"))
    assert any("restart" in c and "deployment/labeled-app" in c for c in calls)

    # Investigator resolves live labels before policy decides.
    u = Usage(10, 10)
    model = ScriptedModel(
        [
            Turn(
                "",
                (ToolCall("c0", "k8s_get", {"kind": "pods"}),),
                "tool",
                u,
                "s",
            ),
            Turn(
                "",
                (
                    ToolCall(
                        "c1",
                        "propose_action",
                        {
                            "kind": "rollout-restart",
                            "target": "labeled-app",
                            "reason": "stuck",
                            "evidence_ids": ["E1"],
                        },
                    ),
                ),
                "tool",
                u,
                "s",
            ),
            Turn("done", (), "end", u, "s"),
        ]
    )
    r = Investigator(
        model,
        Kube(context="ctx", namespace="shop", run=lambda c: (0, "NAME\n", "")).tools(),
        budget=Budget(max_micros=10**9),
        mode="auto-tier1",
        executor=ex,
        scope=scope,
    ).run("AppErrors", {})
    assert r.proposals[0].executed is True


# ---- multi-namespace support -------------------------------------------------------------


def test_read_tools_expose_namespace_arg_only_when_multiple_namespaces_configured():
    single = parse_scope({"namespace": "shop", "read": {"kafka": False, "knowledge": []}})
    single_tools = {t.name: t for t in read_tools(scope=single)}
    assert "namespace" not in single_tools["k8s_get"].params

    multi = parse_scope(
        {
            "namespace": "shop",
            "namespaces": ["shop", "payments"],
            "targets": [
                {"name": "web", "namespace": "shop"},
                {"name": "ledger", "namespace": "payments"},
            ],
            "read": {"kafka": False, "knowledge": []},
        }
    )
    calls: list[list[str]] = []
    kube = Kube(
        context="ctx",
        namespace="shop",
        namespaces=multi.all_namespaces,
        run=lambda c: (calls.append(c), (0, "ok", ""))[1],
    )
    multi_tools = {t.name: t for t in kube.tools()}
    assert multi_tools["k8s_get"].params["namespace"]["enum"] == ["shop", "payments"]
    kube.get("pods", namespace="payments")
    assert calls[-1][:5] == ["kubectl", "--context", "ctx", "-n", "payments"]
    with pytest.raises(ValueError, match="not in scope"):
        kube.get("pods", namespace="kube-system")

    # Per-target namespace is used by KubeExecutor and check_rbac.
    ex_calls: list[list[str]] = []
    ex = KubeExecutor(
        context="ctx",
        namespace="shop",
        scope=multi,
        run=lambda c: (ex_calls.append(c), (0, "yes\n", ""))[1],
    )
    ex(Proposal("rollout-restart", "ledger", "r", ("E1",), 1, "allow", "ok"))
    assert ex_calls[0][:5] == ["kubectl", "--context", "ctx", "-n", "payments"]
    assert check_rbac(multi, context="ctx", run=lambda c: (0, "yes\n", "")) == []

    with pytest.raises(ScopeError, match="not in"):
        parse_scope(
            {
                "namespaces": ["shop"],
                "targets": [{"name": "ledger", "namespace": "other"}],
            }
        )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")
def test_helm_rbac_renders_one_role_per_namespace_and_selector_rules(tmp_path):
    vf = tmp_path / "values.yaml"
    vf.write_text(
        yaml.safe_dump(
            {
                "scope": {
                    "version": 1,
                    "namespace": "shop",
                    "namespaces": ["shop", "payments"],
                    "mode": "approve-all",
                    "targets": [
                        {"name": "web", "namespace": "shop"},
                        {
                            "namespace": "payments",
                            "selector": {"matchLabels": {"watchstander.io/actionable": "true"}},
                        },
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    out = subprocess.run(
        ["helm", "template", "ws", str(CHART), "-f", str(vf), "--show-only", "templates/rbac.yaml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    roles = {d["metadata"]["namespace"]: d for d in docs if d.get("kind") == "Role"}
    bindings = {d["metadata"]["namespace"]: d for d in docs if d.get("kind") == "RoleBinding"}
    assert set(roles) == {"shop", "payments"} and set(bindings) == {"shop", "payments"}

    shop_writes = [r for r in roles["shop"]["rules"] if "patch" in r["verbs"]]
    assert len(shop_writes) == 2
    assert all(r["resourceNames"] == ["web"] for r in shop_writes)

    pay_writes = [r for r in roles["payments"]["rules"] if "patch" in r["verbs"]]
    assert len(pay_writes) == 2
    assert all("resourceNames" not in r for r in pay_writes)


# ---- entry-point policy plugins ----------------------------------------------------------


def test_entry_point_policy_plugins_are_discovered_and_restrict_only(monkeypatch):
    @rule("ep-ask-pricing")
    def ep_rule(req: Request):
        if req.target == "pricing-api":
            return "needs-approval", "entry-point guard"
        return None

    class FakeEP:
        name = "acme-guard"
        value = "watchstander.contrib.rules:acme_guard"

        def load(self):
            return ep_rule

    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group="": [FakeEP()] if group == "watchstander.rules" else [],
    )
    # Entry points are opt-in by default (load_entry_points defaults to False).
    default_scope = parse_scope({"mode": "auto-tier1"})
    pol_default = Policy.from_scope(default_scope)
    assert "ep-ask-pricing" not in pol_default.rule_names
    assert pol_default.decide("rollout-restart", "pricing-api", "auto-tier1").decision == "allow"

    enabled = parse_scope({"mode": "auto-tier1", "policy": {"load_entry_points": True}})
    pol = Policy.from_scope(enabled)
    assert "ep-ask-pricing" in pol.rule_names
    assert pol.decide("rollout-restart", "pricing-api", "auto-tier1").decision == "needs-approval"
    assert pol.decide("rollout-restart", "ledger-service", "auto-tier1").decision == "allow"

    # Entry points must also obey WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES.
    monkeypatch.setenv("WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES", "trusted_pkg")
    with pytest.raises(PermissionError, match="WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES"):
        Policy.from_scope(enabled)
