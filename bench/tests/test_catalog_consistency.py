"""Static checks that tie the fault catalog to the cluster's real alert rules and targets."""

import re
from pathlib import Path

from watchbench.catalog import load_faults
from watchbench.env import DEPLOYMENTS
from watchbench.vocab import canonical_component

ROOT = Path(__file__).resolve().parents[2]
ALERTS = (ROOT / "deploy/helm/shop/templates/alerts.yaml").read_text(encoding="utf-8")
RULES = set(re.findall(r"- alert: (\w+)", ALERTS))
FAULTS = load_faults()


def test_every_expected_alert_is_a_real_rule():
    for f in FAULTS.values():
        missing = set(f.expected_alerts) - RULES
        assert not missing, f"{f.id} waits for alerts no rule defines: {missing}"


def test_every_acceptable_action_targets_something_the_bench_can_act_on():
    for f in FAULTS.values():
        for a in f.remediation.acceptable:
            assert a.target in DEPLOYMENTS, f"{f.id}: no deployment for {a.target!r}"
            assert canonical_component(a.target) is not None


def test_fault_panel_steps_name_switches_the_services_define():
    catalogs = {
        "ledger-service": "apps/ledger-service/src/main/resources/application.yaml",
        "settlement-worker": "apps/settlement-worker/src/main/resources/application.yaml",
        "pricing-api": "apps/pricing-api/pricing_api/faults.py",
    }
    for f in FAULTS.values():
        for step in f.inject:
            if step.type == "fault-panel":
                source = (ROOT / catalogs[step.service]).read_text(encoding="utf-8")
                assert step.fault in source, f"{f.id}: {step.service} has no switch {step.fault}"


def test_recovery_queries_only_use_metrics_the_system_exports():
    known_prefixes = (
        "http_server_requests_seconds",
        "kafka_consumergroup_lag",
        "settlement_",
        "kube_pod_container_status_restarts_total",
        "kube_deployment_status_",
        "pricing_",
    )
    for f in FAULTS.values():
        for check in f.recovery:
            names = set(re.findall(r"([a-z_]+)\{", check.promql)) | set(
                re.findall(r"\(([a-z_]+_total)\[", check.promql)
            )
            for n in names - {"vector"}:
                assert n.startswith(known_prefixes), f"{f.id}: unknown metric {n}"


def test_recovery_queries_filter_on_container_names_the_chart_uses():
    # a filter on a container that does not exist matches nothing, and `or vector(0)` then
    # passes the check whatever the agent did (ledger-memory-leak filtered on "ledger-service")
    apps = (ROOT / "deploy/helm/shop/templates/apps.yaml").read_text(encoding="utf-8")
    containers = set(re.findall(r"- name: (\S+)\n\s+image:", apps))
    assert containers, "no containers found in the chart"
    for f in FAULTS.values():
        for c in f.recovery:
            for name in re.findall(r'container="([^"]+)"', c.promql):
                assert name in containers, f"{f.id}: no container named {name!r} ({containers})"


def test_reverts_unset_what_the_inject_set_rather_than_leaving_a_value_behind():
    for f in FAULTS.values():
        injected = {k for s in f.inject if getattr(s, "type", "") == "set-env" for k in s.env}
        for s in f.revert:
            if getattr(s, "type", "") != "set-env":
                continue
            placeholders = {k for k in injected & set(s.env) if s.env[k] == "baseline"}
            assert not placeholders, (
                f"{f.id}: revert sets {placeholders} to 'baseline'; unset it instead"
            )
