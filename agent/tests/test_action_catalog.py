"""Milestone 2: expanded action catalog (executor, dry-run, exact undo, rules, Helm RBAC)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from watchstander.act import KubeExecutor, parse_cpu_millis, parse_memory_bytes
from watchstander.loop import NothingToRollBack, Proposal
from watchstander.rules import Policy
from watchstander.scope import ScopeError, parse_scope

CHART = Path(__file__).resolve().parents[2] / "deploy" / "helm" / "watchstander"


def _prop(kind: str, target: str, **params) -> Proposal:
    return Proposal(kind, target, "test", ("E1",), 2, "allow", "ok", params=params)


def test_quantity_parsers():
    assert parse_cpu_millis("500m") == 500
    assert parse_cpu_millis("1.5") == 1500
    assert parse_memory_bytes("256Mi") == 256 * 1024**2
    assert parse_memory_bytes("1Gi") == 1024**3
    for bad in ("0", "-100m", "abc"):
        with pytest.raises(ValueError):
            parse_cpu_millis(bad)
    for bad in ("0Mi", "-1Gi", "500foo"):
        with pytest.raises(ValueError):
            parse_memory_bytes(bad)


def test_statefulset_restart_works_and_deployment_only_kinds_refuse():
    calls: list[list[str]] = []
    scope = parse_scope({"targets": [{"name": "redis", "kind": "StatefulSet"}]})
    ex = KubeExecutor(
        context="ctx",
        namespace="shop",
        scope=scope,
        run=lambda c: (calls.append(c), (0, "", ""))[1],
    )
    ex(_prop("rollout-restart", "redis"))
    assert calls[0][-3:] == ["rollout", "restart", "statefulset/redis"]
    assert (
        calls[1][-3:] == ["rollout", "status", "statefulset/redis"]
        or "statefulset/redis" in calls[1]
    )
    with pytest.raises(NothingToRollBack):
        ex.rollback(_prop("rollout-restart", "redis"))
    with pytest.raises(PermissionError):
        ex(_prop("rollback-deployment", "redis"))


def test_delete_pod_verifies_owner_for_deployment_and_statefulset():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "targets": [
                {"name": "pricing-api", "kind": "Deployment"},
                {"name": "redis", "kind": "StatefulSet"},
            ]
        }
    )

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if cmd[-3:] == ["pod/pricing-api-abc-1", "-o", "json"]:
            return (
                0,
                json.dumps(
                    {
                        "metadata": {
                            "ownerReferences": [{"kind": "ReplicaSet", "name": "pricing-api-abc"}]
                        }
                    }
                ),
                "",
            )
        if cmd[-3:] == ["replicaset/pricing-api-abc", "-o", "json"]:
            return (
                0,
                json.dumps(
                    {
                        "metadata": {
                            "ownerReferences": [{"kind": "Deployment", "name": "pricing-api"}]
                        }
                    }
                ),
                "",
            )
        if cmd[-3:] == ["pod/redis-0", "-o", "json"]:
            return (
                0,
                json.dumps(
                    {"metadata": {"ownerReferences": [{"kind": "StatefulSet", "name": "redis"}]}}
                ),
                "",
            )
        if cmd[-3:] == ["pod/rogue-pod", "-o", "json"]:
            return (
                0,
                json.dumps(
                    {"metadata": {"ownerReferences": [{"kind": "StatefulSet", "name": "postgres"}]}}
                ),
                "",
            )
        return 0, "kind: Pod\nmetadata:\n  name: redis-0\n", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    ex(_prop("delete-pod", "pricing-api", pod="pricing-api-abc-1"))
    assert any(c[-2:] == ["delete", "pod/pricing-api-abc-1"] for c in calls)

    dry = ex.dry_run(_prop("delete-pod", "redis", pod="redis-0"))
    assert "delete pod/redis-0" in dry.command
    ex(_prop("delete-pod", "redis", pod="redis-0"))
    with pytest.raises(NothingToRollBack):
        ex.rollback(_prop("delete-pod", "redis", pod="redis-0"))

    with pytest.raises(PermissionError, match="not owned by"):
        ex(_prop("delete-pod", "redis", pod="rogue-pod"))


def test_set_resources_enforces_ratio_and_rolls_back_to_recorded_limits():
    calls: list[list[str]] = []
    scope = parse_scope({"targets": [{"name": "ledger-service", "resources": {"max_ratio": 2.0}}]})
    dep_json = json.dumps(
        {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "ledger",
                                "resources": {"limits": {"memory": "512Mi", "cpu": "500m"}},
                            }
                        ]
                    }
                }
            }
        }
    )

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "-o" in cmd and "json" in cmd:
            return 0, dep_json, ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    with pytest.raises(PermissionError, match=r"exceeds 2\.0x"):
        ex(_prop("set-resources", "ledger-service", memory="2Gi"))
    with pytest.raises(PermissionError, match=r"below 0\.5x"):
        ex(_prop("set-resources", "ledger-service", memory="128Mi"))

    p = _prop("set-resources", "ledger-service", memory="1Gi", cpu="1000m")
    ex(p)
    assert any("--limits=cpu=1000m,memory=1Gi" in c for c in calls)
    calls.clear()
    ex.rollback(p)
    patch_call = next(c for c in calls if "patch" in c and "--type=strategic" in c)
    patch_body = json.loads(patch_call[patch_call.index("-p") + 1])
    restored = patch_body["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
    assert restored == {"memory": "512Mi", "cpu": "500m"}

    with pytest.raises(ScopeError):
        parse_scope({"targets": [{"name": "api", "resources": {"max_ratio": 10.0}}]})


def test_set_config_only_touches_allowlisted_keys_and_rolls_back():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "targets": [
                {
                    "name": "settlement-worker",
                    "configmap": {"name": "settlement-cfg", "allowed_keys": ["BATCH_SIZE"]},
                }
            ]
        }
    )
    pol = Policy.from_scope(scope)
    assert (
        pol.decide(
            "set-config", "settlement-worker", "approve-all", params={"key": "SECRET", "value": "x"}
        ).decision
        == "deny"
    )
    assert (
        pol.decide(
            "set-config",
            "settlement-worker",
            "approve-all",
            params={"key": "BATCH_SIZE", "value": "50"},
        ).decision
        == "needs-approval"
    )

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "json" in cmd:
            return 0, json.dumps({"data": {"BATCH_SIZE": "10"}}), ""
        if "get" in cmd and "yaml" in cmd:
            return 0, "data:\n  BATCH_SIZE: '10'\n", ""
        if "--dry-run=server" in cmd:
            return 0, "data:\n  BATCH_SIZE: '50'\n", ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    p = _prop("set-config", "settlement-worker", key="BATCH_SIZE", value="50")
    dry = ex.dry_run(p)
    assert "-  BATCH_SIZE: '10'" in dry.diff and "+  BATCH_SIZE: '50'" in dry.diff
    ex(p)
    assert any("configmap/settlement-cfg" in c and "patch" in c for c in calls)
    assert any("restart" in c and "deployment/settlement-worker" in c for c in calls)
    calls.clear()
    ex.rollback(p)
    assert any('"10"' in " ".join(c) and "configmap/settlement-cfg" in c for c in calls)
    assert any("restart" in c for c in calls)


def test_replay_dlq_is_tier2_runs_via_job_and_has_no_auto_rollback():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "mode": "auto-tier1",
            "targets": [
                {
                    "name": "settlement-worker",
                    "dlq_job": {
                        "image": "watchstander/dlq-replayer:v1",
                        "command": ["--limit=100"],
                    },
                }
            ],
        }
    )
    pol = Policy.from_scope(scope)
    v = pol.decide("replay-dlq", "settlement-worker", "auto-tier1")
    assert v.decision == "needs-approval" and v.tier == 2

    ex = KubeExecutor(
        context="ctx",
        namespace="shop",
        scope=scope,
        run=lambda c: (
            calls.append(c),
            (0, "kind: Job\nmetadata:\n  name: settlement-worker-dlq-job\n", ""),
        )[1],
    )
    p = _prop("replay-dlq", "settlement-worker")
    dry = ex.dry_run(p)
    assert "create job settlement-worker-dlq-" in dry.command
    assert "+kind: Job" in dry.diff
    calls.clear()
    ex(p)
    create_call = next(c for c in calls if "create" in c and "job" in c)
    job_name = create_call[create_call.index("job") + 1]
    assert job_name.startswith("settlement-worker-dlq-") and len(job_name) <= 63
    assert any("wait" in c and f"job/{job_name}" in c for c in calls)
    with pytest.raises(NothingToRollBack):
        ex.rollback(p)


def test_pause_traffic_and_hpa_bounds_execute_and_roll_back():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "targets": [
                {"name": "loadgen", "replicas": {"min": 0, "max": 5}},
                {"name": "pricing-api", "replicas": {"min": 1, "max": 10}, "hpa": "pricing-hpa"},
            ]
        }
    )

    replicas = [3]

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "scale" in cmd:
            for arg in cmd:
                if arg.startswith("--replicas="):
                    replicas[0] = int(arg.split("=", 1)[1])
        if "jsonpath={.spec.replicas}" in cmd:
            return 0, f"{replicas[0]}\n", ""
        if "horizontalpodautoscaler/pricing-hpa" in cmd and "json" in cmd:
            return 0, json.dumps({"spec": {"minReplicas": 2, "maxReplicas": 6}}), ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    p_pause = _prop("pause-traffic", "loadgen")
    ex(p_pause)
    assert any("--replicas=0" in c for c in calls)
    calls.clear()
    ex.rollback(p_pause)
    assert any("--replicas=3" in c for c in calls)

    pol = Policy.from_scope(scope)
    assert (
        pol.decide(
            "hpa-bounds",
            "pricing-api",
            "approve-all",
            params={"min_replicas": 8, "max_replicas": 4},
        ).decision
        == "deny"
    )
    assert (
        pol.decide("hpa-bounds", "pricing-api", "approve-all", params={"max_replicas": 20}).decision
        == "deny"
    )

    calls.clear()
    p_hpa = _prop("hpa-bounds", "pricing-api", min_replicas=3, max_replicas=8)
    ex(p_hpa)
    assert any(
        "horizontalpodautoscaler/pricing-hpa" in c and '"maxReplicas": 8' in " ".join(c)
        for c in calls
    )
    calls.clear()
    ex.rollback(p_hpa)
    assert any(
        "horizontalpodautoscaler/pricing-hpa" in c and '"maxReplicas": 6' in " ".join(c)
        for c in calls
    )


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")
def test_helm_rbac_renders_statefulset_configmap_hpa_delete_pod_and_job_rules(tmp_path):
    vf = tmp_path / "values.yaml"
    vf.write_text(
        yaml.safe_dump(
            {
                "scope": {
                    "version": 1,
                    "namespace": "shop",
                    "mode": "approve-all",
                    "targets": [
                        {
                            "name": "redis",
                            "kind": "StatefulSet",
                            "actions": ["rollout-restart", "delete-pod"],
                        },
                        {
                            "name": "worker",
                            "configmap": {"name": "worker-cfg", "allowed_keys": ["LOG_LEVEL"]},
                            "hpa": "worker-hpa",
                            "dlq_job": {"image": "acme/replayer:1"},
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
    role = next(d for d in yaml.safe_load_all(out) if d and d.get("kind") == "Role")
    rules = role["rules"]
    assert any(
        "statefulsets" in r["resources"] and r.get("resourceNames") == ["redis"] for r in rules
    )
    assert any(
        "configmaps" in r["resources"] and r.get("resourceNames") == ["worker-cfg"] for r in rules
    )
    assert any(
        "horizontalpodautoscalers" in r["resources"] and r.get("resourceNames") == ["worker-hpa"]
        for r in rules
    )
    assert any(r["resources"] == ["pods"] and r["verbs"] == ["delete"] for r in rules)
    assert any(r["resources"] == ["jobs"] and "create" in r["verbs"] for r in rules)
