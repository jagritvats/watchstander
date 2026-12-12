"""`watchstander serve` as deployed: recovery is wired, approvals need a token, and the chart's
RBAC lets the agent change exactly what the policy lets it change."""

import shutil
import subprocess
import textwrap
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner
from watchstander import policy
from watchstander.act import AlertRecoveryChecker, KubeExecutor
from watchstander.api import Incident
from watchstander.cli import app, build_service
from watchstander.events import EventLog
from watchstander.llm.base import ScriptedModel
from watchstander.recovery import ProgressRecoveryChecker
from watchstander.scope import parse_scope
from watchstander.tools.signals import Signals

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "watchstander"


def _signals(firing: list[str]) -> Signals:
    def handler(request: httpx.Request) -> httpx.Response:
        alerts = [
            {"labels": {"alertname": a, "severity": "page"}, "state": "firing"} for a in firing
        ]
        return httpx.Response(200, json={"status": "success", "data": {"alerts": alerts}})

    return Signals(
        prometheus="http://prom.test", http=httpx.Client(transport=httpx.MockTransport(handler))
    )


def _investigator(mode: str):
    ex = KubeExecutor(context="ctx", namespace="payments", run=lambda cmd: (0, "", ""))
    scope = parse_scope(
        {
            "namespace": "payments",
            "mode": mode,
            "recovery_timeout_seconds": 42,
            "read": {"knowledge": []},
        }
    )
    svc = build_service(
        ScriptedModel([]),
        scope=scope,
        approval_token="t",
        signals=_signals(["OrderApiErrors", "SettlementLagGrowing"]),
        executor_factory=lambda: ex,
    )
    inc = Incident("inc-1", "OrderApiErrors", {}, EventLog())
    return svc, svc.factory(inc.events, lambda p: True, inc), ex


def test_serve_verifies_recovery_on_the_page_and_can_roll_back():
    svc, inv, ex = _investigator("approve-all")
    check = inv.recovery_check
    assert isinstance(check, ProgressRecoveryChecker)
    assert check.alert == "OrderApiErrors"
    assert check.floor_seconds == 42
    # pages already firing when the incident opened are not "new" pages caused by the action
    assert check.initial_firing == {"OrderApiErrors", "SettlementLagGrowing"}
    # a dropped scrape in the scope's namespaces blocks "recovered"
    assert check.namespaces == ("payments",) and check.settings.check_scrape_targets
    assert inv.executor is ex and inv.rollback == ex.rollback
    assert svc.approval_token == "t"


def test_read_only_serve_has_no_executor_and_no_recovery_check():
    _, inv, _ = _investigator("read-only")
    assert inv.executor is None and inv.recovery_check is None


def test_serve_rejects_a_mistyped_mode():
    out = CliRunner().invoke(app, ["serve", "--mode", "readonly"])
    assert out.exit_code != 0 and "must be one of" in out.output


def test_serve_will_not_act_with_unauthenticated_approvals(monkeypatch):
    monkeypatch.delenv("WATCHSTANDER_APPROVAL_TOKEN", raising=False)
    out = CliRunner().invoke(app, ["serve", "--mode", "approve-all"])
    assert out.exit_code != 0 and "need a token" in out.output


def test_investigations_share_one_history_and_know_their_incident():
    svc, inv, _ = _investigator("auto-tier1")
    inc2 = Incident("inc-2", "SettlementLagGrowing", {}, EventLog())
    inv2 = svc.factory(inc2.events, lambda p: True, inc2)
    assert inv.history is inv2.history
    assert (inv.incident_id, inv2.incident_id) == ("inc-1", "inc-2")
    assert inv.scope.namespace == "payments" and "namespace payments" in inv.system


def test_chart_scope_is_valid_and_its_targets_are_the_policy_targets():
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    scope = parse_scope(values["scope"], source="values.yaml scope")
    assert set(scope.target_names) == set(policy.TARGETS)


def test_a_symptom_still_pending_at_the_page_is_not_a_new_page_later():
    """Found live: postgres-latency paged on OrderApiErrors while OrderApiSlow was pending; when
    OrderApiSlow fired after the fix, it was counted as a new page and recovery failed."""
    from watchstander.act import firing_pages

    states = {"at_open": [("OrderApiErrors", "firing"), ("OrderApiSlow", "pending")]}
    states["after_fix"] = [("OrderApiSlow", "firing")]
    phase = ["at_open"]

    def handler(request: httpx.Request) -> httpx.Response:
        alerts = [
            {"labels": {"alertname": n, "severity": "page"}, "state": s}
            for n, s in states[phase[0]]
        ] + [{"labels": {"alertname": "Watchdog", "severity": "none"}, "state": "firing"}]
        return httpx.Response(200, json={"status": "success", "data": {"alerts": alerts}})

    signals = Signals(
        prometheus="http://prom.test", http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    known = firing_pages(signals)
    assert known == {"OrderApiErrors", "OrderApiSlow"}
    phase[0] = "after_fix"
    check = AlertRecoveryChecker(
        signals, "OrderApiErrors", initial_firing=known, sleep=lambda s: None
    )
    assert check(None) is True  # the page cleared; OrderApiSlow is the same incident


def test_config_check_and_explain(tmp_path):
    f = tmp_path / "scope.yaml"
    f.write_text(
        textwrap.dedent(
            """            namespace: payments
            mode: auto-tier1
            targets:
              - name: api
                actions: [rollout-restart, scale-deployment]
                replicas: {min: 2, max: 4}
            policy:
              limits: {max_actions_per_incident: 2, cooldown_seconds: 300}
            """
        ),
        encoding="utf-8",
    )
    runner = CliRunner()
    out = runner.invoke(app, ["config", "check", "--config", str(f), "--json"])
    assert out.exit_code == 0, out.output
    assert '"rollout-restart"' in out.output and "max-actions-per-incident" in out.output
    args = ["config", "explain", "scale-deployment", "api", "--replicas", "9", "--config", str(f)]
    out = runner.invoke(app, args)
    assert out.exit_code == 0 and '"deny"' in out.output and "outside" in out.output
    out = runner.invoke(app, ["config", "explain", "rollout-restart", "api", "--config", str(f)])
    assert '"allow"' in out.output


def test_config_check_names_the_bad_setting(tmp_path):
    f = tmp_path / "bad.yaml"
    f.write_text("kinds:\n  purge-topic: {enabled: true}\n", encoding="utf-8")
    out = CliRunner().invoke(app, ["config", "check", "--config", str(f)])
    assert out.exit_code != 0 and "tier-3 kinds cannot be enabled" in out.output


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")
def test_chart_rbac_omits_read_only_and_empty_targets(tmp_path):
    def role_rules(values_yaml: str | None = None) -> list[dict]:
        cmd = ["helm", "template", "ws", str(CHART), "--show-only", "templates/rbac.yaml"]
        if values_yaml is not None:
            vf = tmp_path / "values.yaml"
            vf.write_text(values_yaml, encoding="utf-8")
            cmd += ["-f", str(vf)]
        rendered = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        docs = [d for d in yaml.safe_load_all(rendered) if d and d.get("kind") == "Role"]
        assert len(docs) == 1
        return docs[0]["rules"]

    def write_rules(rules: list[dict]) -> list[dict]:
        return [r for r in rules if any(v in ("patch", "update") for v in r.get("verbs", []))]

    default_writes = write_rules(role_rules())
    assert len(default_writes) == 2
    for r in default_writes:
        assert set(r["resourceNames"]) == set(policy.TARGETS)
    by_resource = {tuple(r["resources"]): r["verbs"] for r in default_writes}
    # a whole Deployment is only ever patched (restart, rollback); update only on the scale
    assert by_resource == {("deployments",): ["patch"], ("deployments/scale",): ["patch", "update"]}

    # A per-target read-only mode excludes that target from RBAC write verbs.
    mixed = write_rules(
        role_rules(
            "scope:\n  targets:\n    - name: ledger-service\n      mode: read-only\n"
            "    - name: pricing-api\n"
        )
    )
    assert len(mixed) == 2 and all(r["resourceNames"] == ["pricing-api"] for r in mixed)

    # Empty targets or all-read-only targets must not emit an empty resourceNames (which would
    # grant cluster-wide namespace write access).
    assert write_rules(role_rules("scope:\n  targets: []\n")) == []
    assert (
        write_rules(role_rules("scope:\n  targets:\n    - name: api\n      mode: read-only\n"))
        == []
    )
    assert write_rules(role_rules("scope:\n  mode: read-only\n")) == []
