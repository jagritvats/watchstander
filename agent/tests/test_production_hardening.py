"""Production hardening tests: crash-recovery, eviction, GitOps guard, rollback checks,
read auth, SSO identity header, CSP headers, plugin allowlist, query scoping, Helm security."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from watchstander.act import KubeExecutor
from watchstander.api import Service, create_app
from watchstander.budget import Budget
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Investigator, Proposal
from watchstander.rules import Policy
from watchstander.scope import parse_scope
from watchstander.store import StateStore
from watchstander.tools.base import Tool
from watchstander.tools.signals import Signals, check_query_namespaces

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "watchstander"
U = Usage(50, 20)


def _turn(*calls: tuple[str, dict]) -> Turn:
    return Turn(
        "", tuple(ToolCall(f"c{i}", n, a) for i, (n, a) in enumerate(calls)), "tool", U, "s"
    )


def _tools() -> list[Tool]:
    return [
        Tool("prom_query", "", {"promql": {"type": "string"}}, ("promql",), lambda promql: "ok")
    ]


def _wait_for(cond, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


# ---- P1, P2, P3: Crash-recovery, eviction, Dockerfile ------------------------------------


def test_orphaned_approvals_and_incidents_are_interrupted_on_restart(tmp_path):
    db = tmp_path / "state.sqlite"
    store1 = StateStore(db)

    def factory(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "x"})),
                _turn(
                    (
                        "propose_action",
                        {
                            "kind": "scale-deployment",
                            "target": "pricing-api",
                            "reason": "traffic",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                Turn("done", (), "end", U, "s"),
            ]
        )
        return Investigator(
            model,
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="approve-all",
            events=events,
            executor=lambda p: None,
            approver=approver,
        )

    svc1 = Service(factory, approval_timeout_s=0.5, store=store1)
    svc1.open("OrderApiErrors", {"severity": "page", "service": "pricing-api"})
    assert _wait_for(lambda: bool(svc1.approvals) and bool(store1.load_approvals()))
    aid = next(iter(svc1.approvals))
    # Snapshot DB while approval is unanswered & incident is awaiting-approval.
    db_copy = tmp_path / "after-crash.sqlite"
    db_copy.write_bytes(db.read_bytes())
    svc1.answer(aid, False)
    assert _wait_for(lambda: svc1.incidents["inc-1"].status == "closed")
    store1.close()

    # Restart from the crashed snapshot: orphaned incident & approval must be closed.
    store2 = StateStore(db_copy)
    svc2 = Service(factory, approval_timeout_s=0.1, store=store2, max_open_incidents=1)
    client = TestClient(create_app(svc2))
    assert svc2.incidents["inc-1"].status == "interrupted"
    assert any(e["kind"] == "incident.interrupted" for e in svc2.incidents["inc-1"].events.events)
    assert svc2.approvals[aid].done.is_set() and svc2.approvals[aid].timed_out is True
    assert client.post(f"/approvals/{aid}", json={"approve": True}).status_code == 409
    # Dedup & max_open_incidents must NOT be blocked by the interrupted zombie incident.
    inc2 = svc2.open("OrderApiErrors", {"severity": "page", "service": "pricing-api"})
    assert inc2 is not None and inc2.id == "inc-2"
    svc2.threads[-1].join(5)
    store2.close()


def test_closed_incidents_and_finished_threads_are_evicted():
    def factory(events, approver, incident):
        return Investigator(
            ScriptedModel([Turn("done", (), "end", U, "s")]),
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="read-only",
            events=events,
        )

    svc = Service(factory, max_retained_incidents=2)
    for i in range(4):
        inc = svc.open(f"Alert{i}", {"severity": "page"})
        assert inc is not None
        assert _wait_for(
            lambda iid=inc.id: iid not in svc.incidents or svc.incidents[iid].status == "closed"
        )
    assert len(svc.incidents) <= 2
    assert len(svc.threads) <= 2


def test_dockerfile_has_no_literal_newline_escape_and_checks_kubectl_sha256():
    text = (REPO / "agent" / "Dockerfile").read_text(encoding="utf-8")
    assert r"\n" not in text
    assert "kubectl.sha256" in text and "sha256sum -c" in text


# ---- P4, P5: GitOps guard & safe rollback checks -----------------------------------------


def test_gitops_safe_only_denies_spec_mutations_and_allows_restarts():
    scope = parse_scope({"mode": "auto-tier1", "gitops_safe_only": True})
    pol = Policy.from_scope(scope)
    assert pol.decide("rollout-restart", "pricing-api", "auto-tier1").decision == "allow"
    assert pol.decide("escalate", "pricing-api", "auto-tier1").decision == "allow"
    for kind in ("scale-deployment", "rollback-deployment", "pause-traffic"):
        v = pol.decide(kind, "pricing-api", "auto-tier1", params={"replicas": 3})
        assert v.decision == "deny" and "GitOps" in v.reason


def test_dry_run_warns_when_target_is_managed_by_argocd_or_flux():
    argo_yaml = (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: pricing-api\n"
        "  annotations:\n"
        "    argocd.argoproj.io/tracking-id: shop:apps/Deployment:shop/pricing-api\n"
        "spec:\n  replicas: 1\n"
    )
    after_yaml = argo_yaml.replace("replicas: 1", "replicas: 3")

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        if "get" in cmd:
            return 0, argo_yaml, ""
        if "--dry-run=server" in cmd:
            return 0, after_yaml, ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", run=fake_run)
    p = Proposal(
        "scale-deployment",
        "pricing-api",
        "r",
        ("E1",),
        2,
        "needs-approval",
        "",
        params={"replicas": 3},
    )
    dry = ex.dry_run(p)
    assert "WARNING: managed by ArgoCD" in dry.diff
    # Non-spec-mutating restart does not emit a spec-mutation warning.
    p_restart = Proposal("rollout-restart", "pricing-api", "r", ("E1",), 1, "allow", "")
    assert "WARNING: managed by ArgoCD" not in ex.dry_run(p_restart).diff


def test_rollback_refuses_single_revision_and_failed_previous_revision():
    def rs_list(revs: list[tuple[int, dict]]) -> str:
        items = []
        for rev, extra in revs:
            items.append(
                {
                    "metadata": {
                        "name": f"pricing-api-r{rev}",
                        "ownerReferences": [{"kind": "Deployment", "name": "pricing-api"}],
                        "annotations": {
                            "deployment.kubernetes.io/revision": str(rev),
                            **(extra.get("annotations") or {}),
                        },
                    },
                    "status": extra.get("status") or {},
                }
            )
        return json.dumps({"items": items})

    # Single revision -> refused
    ex1 = KubeExecutor(
        context="ctx",
        namespace="shop",
        run=lambda cmd: (0, rs_list([(1, {})]), "") if "replicasets" in cmd else (0, "", ""),
    )
    with pytest.raises(RuntimeError, match="only one revision"):
        ex1(Proposal("rollback-deployment", "pricing-api", "r", ("E1",), 1, "allow", ""))

    # Previous revision has ReplicaFailure -> refused
    failed_prev = rs_list(
        [
            (1, {"status": {"conditions": [{"type": "ReplicaFailure", "status": "True"}]}}),
            (2, {}),
        ]
    )
    ex2 = KubeExecutor(
        context="ctx",
        namespace="shop",
        run=lambda cmd: (0, failed_prev, "") if "replicasets" in cmd else (0, "", ""),
    )
    with pytest.raises(RuntimeError, match="ReplicaFailure"):
        ex2(Proposal("rollback-deployment", "pricing-api", "r", ("E1",), 1, "allow", ""))

    # Previous revision marked rollback-unsafe -> refused
    unsafe_prev = rs_list(
        [(1, {"annotations": {"watchstander.io/rollback-unsafe": "true"}}), (2, {})]
    )
    ex3 = KubeExecutor(
        context="ctx",
        namespace="shop",
        run=lambda cmd: (0, unsafe_prev, "") if "replicasets" in cmd else (0, "", ""),
    )
    with pytest.raises(RuntimeError, match="rollback-unsafe"):
        ex3(Proposal("rollback-deployment", "pricing-api", "r", ("E1",), 1, "allow", ""))


# ---- P6, P7, P8: Auth, Proxy Identity, CSP, Plugin Allowlist, Query Namespace, Helm ------


def test_read_auth_identity_header_and_security_headers():
    def factory(events, approver, incident):
        model = ScriptedModel(
            [
                _turn(("prom_query", {"promql": "x"})),
                _turn(
                    (
                        "propose_action",
                        {
                            "kind": "scale-deployment",
                            "target": "pricing-api",
                            "reason": "r",
                            "evidence_ids": ["E1"],
                        },
                    )
                ),
                Turn("done", (), "end", U, "s"),
            ]
        )
        return Investigator(
            model,
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="approve-all",
            events=events,
            executor=lambda p: None,
            approver=approver,
        )

    svc = Service(
        factory,
        approval_timeout_s=5.0,
        approval_token="app-tok",
        read_token="read-tok",
        require_auth_for_reads=True,
        identity_header="X-Forwarded-Email",
    )
    client = TestClient(create_app(svc))

    # /healthz stays open for kubelet probes; security headers are always set.
    hz = client.get("/healthz")
    assert hz.status_code == 200
    assert hz.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in hz.headers["content-security-policy"]
    assert hz.headers["x-content-type-options"] == "nosniff"

    # Read endpoints require read_token.
    assert client.get("/").status_code == 401
    assert client.get("/incidents").status_code == 401
    assert client.get("/incidents", headers={"authorization": "Bearer read-tok"}).status_code == 200

    svc.open("HighErr", {"severity": "page"})
    assert _wait_for(lambda: svc.approvals)
    aid = next(iter(svc.approvals))
    assert client.get(f"/approvals/{aid}").status_code == 401
    assert (
        client.get(f"/approvals/{aid}", headers={"authorization": "Bearer read-tok"}).status_code
        == 200
    )

    # Approval requires trusted proxy identity header (403) and ignores self-reported approver.
    assert (
        client.post(
            f"/approvals/{aid}",
            json={"approve": True, "approver": "spoofed"},
            headers={"authorization": "Bearer app-tok"},
        ).status_code
        == 403
    )
    ok = client.post(
        f"/approvals/{aid}",
        json={"approve": True, "approver": "spoofed"},
        headers={"authorization": "Bearer app-tok", "X-Forwarded-Email": "oncall@acme.io"},
    )
    assert ok.status_code == 200 and ok.json()["approved_by"] == "oncall@acme.io"
    assert _wait_for(lambda: svc.incidents["inc-1"].status == "closed")


def test_plugin_prefix_allowlist_blocks_untrusted_modules(monkeypatch):
    monkeypatch.setenv("WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES", "watchstander")
    ok_scope = parse_scope(
        {
            "policy": {
                "plugins": ["watchstander.contrib.rules:business_hours_only_for_wide_actions"],
                "load_entry_points": False,
            }
        }
    )
    assert Policy.from_scope(ok_scope)

    bad_scope = parse_scope({"policy": {"plugins": ["os:system"], "load_entry_points": False}})
    with pytest.raises(PermissionError, match="WATCHSTANDER_ALLOWED_PLUGIN_PREFIXES"):
        Policy.from_scope(bad_scope)


def test_query_namespace_enforcement():
    check_query_namespaces('up{namespace="shop"}', ("shop",))
    check_query_namespaces('up{namespace=~"shop|payments"}', ("shop", "payments"))
    for bad in (
        "up",
        'up{namespace="kube-system"}',
        'up{namespace!="shop"}',
        'up{namespace=~".*"}',
        'up{namespace=~"shop|kube-system"}',
    ):
        with pytest.raises(ValueError):
            check_query_namespaces(bad, ("shop", "payments"))

    sig = Signals(
        prometheus="http://prom.test",
        loki="http://loki.test",
        http=httpx.Client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"data": {"resultType": "vector", "result": []}})
            )
        ),
        allowed_namespaces=("shop",),
    )
    with pytest.raises(ValueError, match="namespace"):
        sig.prom_query('up{namespace="kube-system"}')
    with pytest.raises(ValueError, match="namespace"):
        sig.logs('{namespace="kube-system"}')
    assert "empty" in sig.prom_query('up{namespace="shop"}')


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")
def test_helm_renders_validating_admission_policy_and_network_policy():
    out = subprocess.run(
        [
            "helm",
            "template",
            "ws",
            str(CHART),
            "--set",
            "admissionPolicy.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "readAuth.tokenSecret=ws-read-tok",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    kinds = {d.get("kind") for d in docs}
    assert {
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
        "NetworkPolicy",
    } <= kinds
    dep = next(d for d in docs if d.get("kind") == "Deployment")
    envs = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    assert any(e["name"] == "WATCHSTANDER_READ_TOKEN" for e in envs)

    # Default allows observability namespace; empty allowedIngressNamespaces denies all (from: []).
    np = next(d for d in docs if d.get("kind") == "NetworkPolicy")
    assert np["spec"]["ingress"][0]["from"] == [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "observability"}}}
    ]
    assert "Egress" in np["spec"]["policyTypes"]
    assert any(
        "169.254.169.254/32" in (peer.get("ipBlock", {}).get("except") or [])
        for rule in np["spec"]["egress"]
        for peer in rule.get("to", [])
    )

    out_deny = subprocess.run(
        [
            "helm",
            "template",
            "ws",
            str(CHART),
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "networkPolicy.allowedIngressNamespaces={}",
            "--show-only",
            "templates/networkpolicy.yaml",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    np_deny = next(
        d for d in yaml.safe_load_all(out_deny) if d and d.get("kind") == "NetworkPolicy"
    )
    assert np_deny["spec"]["ingress"][0]["from"] == []

    # ValidatingAdmissionPolicy locks initContainers, volumes, envFrom, and hostNetwork.
    vap = next(d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy")
    cel = "\n".join(v["expression"] for v in vap["spec"]["validations"])
    for field in ("initContainers", "volumes", "envFrom", "hostNetwork"):
        assert field in cel


# ---- Adversarial regression tests --------------------------------------------------------


def test_dry_run_uses_real_kubectl_verbs_for_restart_and_delete_pod():
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "pod/pricing-api-1" in cmd and "json" in cmd:
            return (
                0,
                json.dumps(
                    {"metadata": {"ownerReferences": [{"kind": "ReplicaSet", "name": "rs-1"}]}}
                ),
                "",
            )
        if "get" in cmd and "replicaset/rs-1" in cmd:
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
        return 0, "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: pricing-api\n", ""

    scope = parse_scope(
        {"targets": [{"name": "pricing-api", "actions": ["rollout-restart", "delete-pod"]}]}
    )
    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)

    ex.dry_run(Proposal("rollout-restart", "pricing-api", "r", ("E1",), 1, "allow", ""))
    assert any("patch" in c and "--dry-run=server" in c and "-o" in c for c in calls)
    assert not any("rollout" in c and "--dry-run=server" in c for c in calls)

    calls.clear()
    ex.dry_run(
        Proposal(
            "delete-pod",
            "pricing-api",
            "r",
            ("E1",),
            2,
            "needs-approval",
            "",
            params={"pod": "pricing-api-1"},
        )
    )
    del_calls = [c for c in calls if "delete" in c]
    assert len(del_calls) == 1
    assert "--dry-run=server" in del_calls[0] and "-o" not in del_calls[0]


def test_query_namespace_guard_blocks_bypass_vectors_and_applies_to_presupplied_signals():
    from watchstander.tools import read_tools

    for bypass in (
        'up{namespace="shop"} or kube_pod_info',
        'kube_pod_info # {namespace="shop"}',
        "up{namespace='kube-system'}",
        "up{namespace=`kube-system`}",
        'up{namespace=~"shop."}',
        'up{msg="namespace=\\"shop\\""}',
    ):
        with pytest.raises(ValueError):
            check_query_namespaces(bypass, ("shop",))

    # Even when a pre-built Signals is passed into read_tools(), enforce_namespace_queries applies.
    scope = parse_scope(
        {
            "namespace": "shop",
            "read": {"enforce_namespace_queries": True, "kafka": False, "knowledge": []},
        }
    )
    presupplied = Signals(
        prometheus="http://prom.test",
        loki="http://loki.test",
        tempo="http://tempo.test",
        http=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": []}))
        ),
    )
    tools = {t.name: t for t in read_tools(signals=presupplied, scope=scope)}
    with pytest.raises(ValueError, match="namespace"):
        tools["prom_query"].fn(promql="kube_pod_info")
    # traces() must reject tag/query injection in service name.
    with pytest.raises(ValueError, match="invalid service"):
        presupplied.traces("pricing-api&limit=1000")


def test_overnight_freeze_window_and_empty_window_validation():
    from datetime import UTC, datetime

    from watchstander.rules import in_window
    from watchstander.scope import FreezeWindow, ScopeError

    with pytest.raises(ScopeError, match="freeze start and end cannot be equal"):
        parse_scope({"policy": {"freeze": [{"start": "12:00", "end": "12:00", "reason": "bad"}]}})

    w = FreezeWindow(days=("fri",), start="22:00", end="06:00", timezone="UTC")
    # Friday 02:00 UTC is BEFORE Friday 22:00 -> NOT frozen.
    assert in_window(w, datetime(2026, 4, 17, 2, 0, tzinfo=UTC)) is False
    # Friday 23:00 UTC -> frozen.
    assert in_window(w, datetime(2026, 4, 17, 23, 0, tzinfo=UTC)) is True
    # Saturday 02:00 UTC (continues from Friday 22:00) -> frozen.
    assert in_window(w, datetime(2026, 4, 18, 2, 0, tzinfo=UTC)) is True
    # Saturday 06:00 UTC -> NOT frozen.
    assert in_window(w, datetime(2026, 4, 18, 6, 0, tzinfo=UTC)) is False


def test_plugin_rejects_private_attrs_and_read_auth_never_falls_back_to_approval_token():
    bad = parse_scope({"policy": {"plugins": ["watchstander.rules:__builtins__"]}})
    with pytest.raises(PermissionError, match="private attribute"):
        Policy.from_scope(bad)

    svc = Service(
        lambda e, a, i: Investigator(
            ScriptedModel([Turn("done", (), "end", U, "s")]),
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="read-only",
            events=e,
        ),
        approval_token="app-tok",
        read_token=None,
        require_auth_for_reads=True,
    )
    client = TestClient(create_app(svc))
    # approval_token must NOT unlock read endpoints when read_token is unset (fail closed).
    assert client.get("/incidents", headers={"authorization": "Bearer app-tok"}).status_code == 401


def test_selector_and_multi_ns_rules_and_history_isolation():
    from watchstander.rules import ActionHistory, explain

    scope = parse_scope(
        {
            "namespace": "shop",
            "namespaces": ["shop", "payments"],
            "mode": "auto-tier1",
            "policy": {"limits": {"cooldown_seconds": 600}},
            "targets": [
                {
                    "name": "api",
                    "namespace": "shop",
                    "replicas": {"min": 1, "max": 3},
                },
                {
                    "name": "api",
                    "namespace": "payments",
                    "replicas": {"min": 2, "max": 10},
                },
                {
                    "namespace": "shop",
                    "selector": {"matchLabels": {"tier": "worker"}},
                    "configmap": {"name": "worker-cfg", "allowed_keys": ["BATCH"]},
                },
            ],
        }
    )
    pol = Policy.from_scope(scope)
    # Multi-ns same-name targets enforce their own replica bounds.
    assert (
        pol.decide(
            "scale-deployment", "api", "approve-all", params={"replicas": 5}, namespace="shop"
        ).decision
        == "deny"
    )
    assert (
        pol.decide(
            "scale-deployment", "api", "approve-all", params={"replicas": 5}, namespace="payments"
        ).decision
        == "needs-approval"
    )
    # Ambiguous target without namespace fails closed.
    assert pol.decide("rollout-restart", "api", "auto-tier1").decision == "deny"
    # Selector target resolves configmap rules and explain() forwards labels/namespace.
    assert (
        pol.decide(
            "set-config",
            "dyn-worker",
            "approve-all",
            params={"key": "BATCH", "value": "5"},
            namespace="shop",
            labels={"tier": "worker"},
        ).decision
        == "needs-approval"
    )
    tr = explain(
        pol,
        "set-config",
        "dyn-worker",
        "approve-all",
        params={"key": "BATCH", "value": "5"},
        namespace="shop",
        labels={"tier": "worker"},
    )
    assert tr["decision"] == "needs-approval" and tr["core"]["decision"] == "needs-approval"

    # ActionHistory cooldown is isolated per (namespace, target).
    hist = ActionHistory()
    hist.finish("inc-1", "rollout-restart", "api", executed=True, namespace="shop")
    assert (
        pol.decide(
            "rollout-restart", "api", "auto-tier1", incident="inc-2", history=hist, namespace="shop"
        ).decision
        == "deny"
    )
    assert (
        pol.decide(
            "rollout-restart",
            "api",
            "auto-tier1",
            incident="inc-2",
            history=hist,
            namespace="payments",
        ).decision
        == "allow"
    )


def test_set_resources_refuses_missing_baseline_and_hpa_clears_unset_min_on_rollback():
    calls: list[list[str]] = []
    scope = parse_scope(
        {
            "targets": [
                {
                    "name": "api",
                    "replicas": {"min": 1, "max": 10},
                    "resources": {"max_ratio": 2.0},
                    "hpa": "api-hpa",
                },
            ]
        }
    )
    no_limits_dep = json.dumps(
        {"spec": {"template": {"spec": {"containers": [{"name": "api", "resources": {}}]}}}}
    )
    mem_only_dep = json.dumps(
        {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "api", "resources": {"limits": {"memory": "512Mi"}}}
                        ]
                    }
                }
            }
        }
    )
    dep_payload = [no_limits_dep]

    def fake_run(cmd: list[str]) -> tuple[int, str, str]:
        calls.append(cmd)
        if "get" in cmd and "deployment/api" in cmd:
            return 0, dep_payload[0], ""
        if "get" in cmd and "horizontalpodautoscaler/api-hpa" in cmd:
            return 0, json.dumps({"spec": {"maxReplicas": 6}}), ""
        return 0, "", ""

    ex = KubeExecutor(context="ctx", namespace="shop", scope=scope, run=fake_run)
    with pytest.raises(PermissionError, match="no current memory baseline"):
        ex(Proposal("set-resources", "api", "r", ("E1",), 2, "allow", "", params={"memory": "1Gi"}))

    # When memory existed but cpu did not, rollback clears newly added cpu with null.
    dep_payload[0] = mem_only_dep
    p_res = Proposal("set-resources", "api", "r", ("E1",), 2, "allow", "", params={"memory": "1Gi"})
    ex(p_res)
    calls.clear()
    ex.rollback(p_res)
    patch_call = next(c for c in calls if "patch" in c and "--type=strategic" in c)
    body = json.loads(patch_call[patch_call.index("-p") + 1])
    assert body["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"] == {
        "memory": "512Mi"
    }

    # HPA without prior minReplicas must restore minReplicas: null on rollback.
    calls.clear()
    p_hpa = Proposal(
        "hpa-bounds",
        "api",
        "r",
        ("E1",),
        2,
        "allow",
        "",
        params={"min_replicas": 2, "max_replicas": 8},
    )
    ex(p_hpa)
    calls.clear()
    ex.rollback(p_hpa)
    hpa_patch = next(c for c in calls if "horizontalpodautoscaler/api-hpa" in c and "patch" in c)
    assert json.loads(hpa_patch[hpa_patch.index("-p") + 1]) == {
        "spec": {"minReplicas": None, "maxReplicas": 6}
    }


def test_store_restore_ignores_unknown_proposal_fields(tmp_path):
    db = tmp_path / "future.sqlite"
    store = StateStore(db)
    store._conn.execute(
        """
        INSERT INTO approvals
            (id, incident_id, proposal_json, answered, approved, approved_by, updated_at)
        VALUES (?, ?, ?, 0, 0, NULL, 1.0)
        """,
        (
            "inc-1-a1",
            "inc-1",
            json.dumps(
                {
                    "kind": "rollout-restart",
                    "target": "pricing-api",
                    "reason": "r",
                    "evidence_ids": ["E1"],
                    "tier": 1,
                    "decision": "needs-approval",
                    "policy_reason": "ok",
                    "future_field_from_v2": {"nested": True},
                }
            ),
        ),
    )
    store._conn.commit()
    svc = Service(
        lambda e, a, i: Investigator(
            ScriptedModel([Turn("done", (), "end", U, "s")]),
            _tools(),
            budget=Budget(max_micros=10**9),
            mode="read-only",
            events=e,
        ),
        store=store,
    )
    assert "inc-1-a1" in svc.approvals
    assert svc.approvals["inc-1-a1"].timed_out is True
    store.close()
