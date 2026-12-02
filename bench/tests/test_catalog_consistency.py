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
