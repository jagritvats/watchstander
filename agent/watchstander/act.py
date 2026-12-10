"""Carries out actions the policy allowed. The only code in the agent that changes the cluster.

It re-checks the catalog and scope itself (defence in depth: a bug that skipped `policy.decide`
still cannot purge a topic or touch an unconfigured ConfigMap from here), and supports every
runnable tier 1-2 kind with a kubectl form, a server-side dry run, and either an exact undo or
an explicit `NothingToRollBack`.
"""

from __future__ import annotations

import difflib
import json
import re
import secrets
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import yaml

from .loop import NothingToRollBack, Proposal, StillConverging
from .policy import CATALOG, SPEC_MUTATING
from .scope import DEFAULT_SCOPE, RESOURCE_RATIO_CEILING, Scope, Target, narrower
from .tools.kube import Runner, _default_context, _run, kubectl_base, name_ok
from .tools.signals import Signals

#: The kinds this executor can carry out. The policy denies the rest, so no one approves them.
SUPPORTED = frozenset(
    {
        "rollout-restart",
        "rollback-deployment",
        "delete-pod",
        "scale-deployment",
        "set-resources",
        "set-config",
        "replay-dlq",
        "pause-traffic",
        "hpa-bounds",
    }
)
_REVISION = r"jsonpath={.metadata.annotations.deployment\.kubernetes\.io/revision}"
_VOLATILE_META = frozenset(
    {"managedFields", "resourceVersion", "uid", "generation", "creationTimestamp", "selfLink"}
)
_CPU_RE = re.compile(r"^(\d+(?:\.\d+)?)(m)?$")
_MEM_UNITS: dict[str, int] = {
    "": 1,
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "k": 1000,
    "M": 1000**2,
    "G": 1000**3,
    "T": 1000**4,
}
_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)(Ki|Mi|Gi|Ti|k|M|G|T)?$")


def parse_cpu_millis(value: str) -> float:
    m = _CPU_RE.match(value.strip())
    if not m:
        raise ValueError(f"invalid CPU quantity: {value!r}")
    num = float(m.group(1))
    out = num if m.group(2) == "m" else num * 1000.0
    if out <= 0:
        raise ValueError(f"CPU quantity must be positive: {value!r}")
    return out


def parse_memory_bytes(value: str) -> float:
    m = _MEM_RE.match(value.strip())
    if not m:
        raise ValueError(f"invalid memory quantity: {value!r}")
    num = float(m.group(1))
    unit = m.group(2) or ""
    out = num * _MEM_UNITS[unit]
    if out <= 0:
        raise ValueError(f"memory quantity must be positive: {value!r}")
    return out


@dataclass(frozen=True)
class DryRunResult:
    command: str
    diff: str


def _normalize_manifest(text: str) -> list[str]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return text.splitlines()
    if not isinstance(doc, dict):
        return text.splitlines()
    clean: dict[str, Any] = {k: v for k, v in doc.items() if k != "status"}
    meta = clean.get("metadata")
    if isinstance(meta, dict):
        clean["metadata"] = {k: v for k, v in meta.items() if k not in _VOLATILE_META}
    return yaml.safe_dump(clean, sort_keys=True).splitlines()


def _yaml_diff(before: str, after: str, *, label: str) -> str:
    diff = difflib.unified_diff(
        _normalize_manifest(before),
        _normalize_manifest(after),
        fromfile=f"before {label}",
        tofile=f"after {label}",
        lineterm="",
        n=3,
    )
    return "\n".join(diff)


def _gitops_manager(manifest_yaml: str) -> str | None:
    """Detect ArgoCD or Flux ownership from a resource's metadata annotations/labels."""
    try:
        doc = yaml.safe_load(manifest_yaml)
    except yaml.YAMLError:
        return None
    if not isinstance(doc, dict):
        return None
    meta = doc.get("metadata") or {}
    if not isinstance(meta, dict):
        return None
    anns = meta.get("annotations") or {}
    labels = meta.get("labels") or {}
    if isinstance(anns, dict) and "argocd.argoproj.io/tracking-id" in anns:
        return f"ArgoCD ({anns['argocd.argoproj.io/tracking-id']})"
    if isinstance(labels, dict) and "argocd.argoproj.io/instance" in labels:
        return f"ArgoCD ({labels['argocd.argoproj.io/instance']})"
    for key in ("kustomize.toolkit.fluxcd.io/name", "helm.toolkit.fluxcd.io/name"):
        if isinstance(labels, dict) and key in labels:
            return f"Flux ({labels[key]})"
    return None


def _with_gitops_warning(diff: str, manifest_yaml: str, kind: str) -> str:
    if kind not in SPEC_MUTATING:
        return diff
    mgr = _gitops_manager(manifest_yaml)
    if not mgr:
        return diff
    banner = (
        f"# WARNING: managed by {mgr} — {kind} mutates cluster specs and may be "
        "reverted by GitOps self-heal"
    )
    return f"{banner}\n{diff}" if diff else banner


@dataclass
class KubeExecutor:
    context: str = field(default_factory=_default_context)
    namespace: str = "shop"
    run: Runner = field(default=_run)
    #: For scale-deployment without a proposed count. None (the default) refuses: a scale with no
    #: count is ambiguous, and a fixed default can cut capacity in the middle of an incident.
    replicas: int | None = None
    supported: frozenset[str] = SUPPORTED
    #: Re-checked here (defence in depth): only the scope's targets, never tier 3.
    scope: Scope = DEFAULT_SCOPE
    #: (ns, target) -> (replicas before the scale, replicas the agent set)
    _previous_replicas: dict[tuple[str, str], tuple[int, int]] = field(
        default_factory=dict, repr=False
    )
    #: (ns, target) -> (revision before the rollback, revision it produced)
    _revisions: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict, repr=False)
    #: (ns, target) -> (container, previous limits dict, requested limits dict)
    _previous_resources: dict[tuple[str, str], tuple[str, dict[str, str], dict[str, str]]] = field(
        default_factory=dict, repr=False
    )
    #: (ns, target, configmap, key) -> previous string value or None if key was absent
    _previous_config: dict[tuple[str, str, str, str], str | None] = field(
        default_factory=dict, repr=False
    )
    #: (ns, hpa_name) -> (previous minReplicas, previous maxReplicas)
    _previous_hpa: dict[tuple[str, str], tuple[int | None, int | None]] = field(
        default_factory=dict, repr=False
    )

    def resolve_labels(
        self, target: str, namespace: str | None = None, *, kind: str = "Deployment"
    ) -> dict[str, str] | None:
        """Fetch live metadata.labels for a workload (used to verify selector-based targets)."""
        try:
            ref = f"{kind.lower()}/{name_ok(target)}"
            raw = self._k_out("get", ref, "-o", "json", namespace=namespace)
            obj = json.loads(raw)
        except Exception:
            return None
        labels = obj.get("metadata", {}).get("labels")
        return dict(labels) if isinstance(labels, dict) else {}

    def _resolve_target(self, p: Proposal, what: str) -> tuple[Target, str, str]:
        req_ns = p.params.get("namespace")
        ns_filter = str(req_ns) if isinstance(req_ns, str) and req_ns else None
        fallback_ns = (
            self.namespace
            if self.namespace in self.scope.all_namespaces
            else self.scope.default_namespace
        )
        t = self.scope.target(p.target, namespace=ns_filter)
        if t is None and self.scope.has_selectors and p.target:
            probe_ns = ns_filter or fallback_ns
            for cand_kind in ("Deployment", "StatefulSet"):
                live = self.resolve_labels(p.target, probe_ns, kind=cand_kind)
                if live is not None:
                    cand = self.scope.target(
                        p.target, namespace=probe_ns, labels=live, kind=cand_kind
                    )
                    if cand is not None:
                        t = cand
                        break
        tier = max(CATALOG.get(p.kind, 99), self.scope.tier_of(p.kind))
        if tier >= 3 or t is None or not t.allows(p.kind):
            raise PermissionError(f"refusing {what}{p.kind} on {p.target}")
        wname = name_ok(t.name or str(p.target or ""))
        if p.kind in ("rollback-deployment", "scale-deployment") and t.kind != "Deployment":
            raise PermissionError(f"refusing {what}{p.kind} on {t.kind}/{wname}")
        ns = t.namespace or ns_filter or fallback_ns
        return t, wname, ns

    def _ref(self, t: Target, wname: str) -> str:
        return f"{t.kind.lower()}/{name_ok(wname)}"

    def _replicas(self, p: Proposal, t: Target) -> int:
        wanted = p.params.get("replicas", self.replicas)
        if wanted is None:
            raise ValueError(f"scale-deployment on {p.target} needs a replica count")
        return max(t.replicas.min, min(int(wanted), t.replicas.max))

    def _config_args(self, p: Proposal, t: Target, wname: str) -> tuple[str, str, str]:
        if t.configmap is None:
            raise PermissionError(f"refusing set-config on {wname}: no configmap in scope")
        key = p.params.get("key")
        val = p.params.get("value")
        if not isinstance(key, str) or key not in t.configmap.allowed_keys:
            raise PermissionError(f"refusing set-config key {key!r} on {wname}")
        if not isinstance(val, str):
            raise ValueError("set-config requires a string value")
        return name_ok(t.configmap.name), key, val

    def _hpa_patch_spec(self, p: Proposal, t: Target, wname: str) -> tuple[str, dict[str, int]]:
        hpa = name_ok(t.hpa or wname)
        spec: dict[str, int] = {}
        for param_key, k8s_key in (
            ("min_replicas", "minReplicas"),
            ("max_replicas", "maxReplicas"),
        ):
            val = p.params.get(param_key)
            if val is None:
                continue
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{param_key} must be a whole number, not {val!r}")
            n = val
            if not t.replicas.min <= n <= t.replicas.max:
                raise PermissionError(
                    f"{param_key}={n} is outside {wname}'s bounds "
                    f"{t.replicas.min}..{t.replicas.max}"
                )
            spec[k8s_key] = n
        if not spec:
            raise ValueError("hpa-bounds requires min_replicas or max_replicas")
        if (
            "minReplicas" in spec
            and "maxReplicas" in spec
            and spec["minReplicas"] > spec["maxReplicas"]
        ):
            raise ValueError("min_replicas cannot exceed max_replicas")
        return hpa, spec

    def _dlq_job_args(self, p: Proposal, t: Target, wname: str) -> tuple[str, list[str]]:
        if t.dlq_job is None:
            raise PermissionError(f"refusing replay-dlq on {wname}: no dlq_job in scope")
        suffix = f"-dlq-{int(time.time())}-{secrets.token_hex(3)}"
        prefix = wname[: max(1, 63 - len(suffix))].rstrip("-.")
        job = name_ok(f"{prefix}{suffix}")
        args = ["create", "job", job, f"--image={t.dlq_job.image}"]
        if t.dlq_job.command:
            args += ["--", *t.dlq_job.command]
        return job, args

    def _verify_pod_owner(self, pod: str, t: Target, wname: str, ns: str) -> None:
        raw = self._k_out("get", f"pod/{pod}", "-o", "json", namespace=ns)
        obj = json.loads(raw)
        owners = obj.get("metadata", {}).get("ownerReferences") or []
        if t.kind == "StatefulSet":
            if any(o.get("kind") == "StatefulSet" and o.get("name") == wname for o in owners):
                return
            raise PermissionError(f"pod {pod} is not owned by StatefulSet/{wname}")
        for owner in owners:
            if owner.get("kind") == "ReplicaSet" and owner.get("name"):
                rs_raw = self._k_out(
                    "get", f"replicaset/{name_ok(owner['name'])}", "-o", "json", namespace=ns
                )
                rs = json.loads(rs_raw)
                rs_owners = rs.get("metadata", {}).get("ownerReferences") or []
                if any(o.get("kind") == "Deployment" and o.get("name") == wname for o in rs_owners):
                    return
        raise PermissionError(f"pod {pod} is not owned by Deployment/{wname}")

    def _resources_plan(
        self, p: Proposal, t: Target, ref: str, ns: str
    ) -> tuple[str, dict[str, str], dict[str, str]]:
        req_limits: dict[str, str] = {}
        if p.params.get("memory"):
            req_limits["memory"] = str(p.params["memory"])
            parse_memory_bytes(req_limits["memory"])
        if p.params.get("cpu"):
            req_limits["cpu"] = str(p.params["cpu"])
            parse_cpu_millis(req_limits["cpu"])
        if not req_limits:
            raise ValueError("set-resources requires memory and/or cpu limit")

        obj = json.loads(self._k_out("get", ref, "-o", "json", namespace=ns))
        containers = obj.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []
        if not containers:
            raise RuntimeError(f"{ref} has no containers")
        wanted_c = p.params.get("container")
        if wanted_c is not None:
            container = next((c for c in containers if c.get("name") == wanted_c), None)
            if container is None:
                raise ValueError(f"container {wanted_c!r} not found in {ref}")
        else:
            container = containers[0]
        cname = name_ok(str(container["name"]))
        cur_limits = dict(container.get("resources", {}).get("limits") or {})
        cur_requests = dict(container.get("resources", {}).get("requests") or {})
        ratio = min(t.resources.max_ratio, RESOURCE_RATIO_CEILING)
        min_ratio = t.resources.min_ratio

        if "memory" in req_limits:
            cur_mem = cur_limits.get("memory") or cur_requests.get("memory")
            if not cur_mem:
                raise PermissionError(
                    f"refusing set-resources memory on {ref}/{cname}: no current memory baseline"
                )
            cur_b = parse_memory_bytes(cur_mem)
            new_b = parse_memory_bytes(req_limits["memory"])
            if new_b > cur_b * ratio:
                raise PermissionError(
                    f"memory {req_limits['memory']} exceeds {ratio}x current limit {cur_mem}"
                )
            if new_b < cur_b * min_ratio:
                raise PermissionError(
                    f"memory {req_limits['memory']} is below {min_ratio}x current limit {cur_mem}"
                )
        if "cpu" in req_limits:
            cur_cpu = cur_limits.get("cpu") or cur_requests.get("cpu")
            if not cur_cpu:
                raise PermissionError(
                    f"refusing set-resources cpu on {ref}/{cname}: no current cpu baseline"
                )
            cur_m = parse_cpu_millis(cur_cpu)
            new_m = parse_cpu_millis(req_limits["cpu"])
            if new_m > cur_m * ratio:
                raise PermissionError(
                    f"cpu {req_limits['cpu']} exceeds {ratio}x current limit {cur_cpu}"
                )
            if new_m < cur_m * min_ratio:
                raise PermissionError(
                    f"cpu {req_limits['cpu']} is below {min_ratio}x current limit {cur_cpu}"
                )
        return cname, cur_limits, req_limits

    def _format_limits(self, limits: dict[str, str]) -> str:
        return ",".join(f"{k}={v}" for k, v in sorted(limits.items()))

    def _mutate_args(self, p: Proposal, t: Target, wname: str) -> list[str]:
        ref = self._ref(t, wname)
        if p.kind == "rollout-restart":
            return ["rollout", "restart", ref]
        if p.kind == "rollback-deployment":
            to_rev = p.params.get("to_revision")
            if to_rev is not None:
                if not isinstance(to_rev, int) or isinstance(to_rev, bool) or to_rev < 1:
                    raise ValueError(f"to_revision must be a positive integer, not {to_rev!r}")
                return ["rollout", "undo", ref, f"--to-revision={to_rev}"]
            return ["rollout", "undo", ref]
        if p.kind == "delete-pod":
            pod = name_ok(str(p.params.get("pod") or ""))
            return ["delete", f"pod/{pod}"]
        if p.kind == "scale-deployment":
            return ["scale", ref, f"--replicas={self._replicas(p, t)}"]
        if p.kind == "pause-traffic":
            return ["scale", ref, "--replicas=0"]
        if p.kind == "set-config":
            cm, key, val = self._config_args(p, t, wname)
            patch = json.dumps({"data": {key: val}})
            return ["patch", f"configmap/{cm}", "--type=merge", "-p", patch]
        if p.kind == "hpa-bounds":
            hpa, spec = self._hpa_patch_spec(p, t, wname)
            return [
                "patch",
                f"horizontalpodautoscaler/{hpa}",
                "--type=merge",
                "-p",
                json.dumps({"spec": spec}),
            ]
        if p.kind == "replay-dlq":
            _, args = self._dlq_job_args(p, t, wname)
            return args
        if p.kind == "set-resources":
            limits: dict[str, str] = {}
            if p.params.get("memory"):
                limits["memory"] = str(p.params["memory"])
            if p.params.get("cpu"):
                limits["cpu"] = str(p.params["cpu"])
            args = ["set", "resources", ref]
            if p.params.get("container"):
                args += ["-c", name_ok(str(p.params["container"]))]
            args.append(f"--limits={self._format_limits(limits)}")
            return args
        raise NotImplementedError(f"no executor for {p.kind}")

    def command(self, p: Proposal) -> str:
        t, wname, ns = self._resolve_target(p, "")
        return shlex.join([*kubectl_base(self.context, ns), *self._mutate_args(p, t, wname)])

    def dry_run(self, p: Proposal) -> DryRunResult:
        t, wname, ns = self._resolve_target(p, "dry-run of ")
        ref = self._ref(t, wname)
        if p.kind == "rollout-restart":
            # Real `kubectl rollout restart` has no --dry-run flag; dry-run the equivalent
            # strategic annotation patch server-side while keeping the readable command.
            cmd_str = shlex.join([*kubectl_base(self.context, ns), "rollout", "restart", ref])
            ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            patch = json.dumps(
                {
                    "spec": {
                        "template": {
                            "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": ts}}
                        }
                    }
                }
            )
            before = self._k_out("get", ref, "-o", "yaml", namespace=ns)
            after = self._k_out(
                "patch",
                ref,
                "--type=strategic",
                "-p",
                patch,
                "--dry-run=server",
                "-o",
                "yaml",
                namespace=ns,
            )
            return DryRunResult(command=cmd_str, diff=_yaml_diff(before, after, label=ref))
        if p.kind == "delete-pod":
            pod = name_ok(str(p.params.get("pod") or ""))
            self._verify_pod_owner(pod, t, wname, ns)
            args = ["delete", f"pod/{pod}"]
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            before = self._k_out("get", f"pod/{pod}", "-o", "yaml", namespace=ns)
            # Real `kubectl delete` rejects `-o yaml`; validate server-side without `-o yaml`.
            self._k_out(*args, "--dry-run=server", namespace=ns)
            return DryRunResult(command=cmd_str, diff=_yaml_diff(before, "", label=f"pod/{pod}"))
        if p.kind == "rollback-deployment":
            args = self._mutate_args(p, t, wname)
            self._verify_rollback_target(wname, ns, to_revision=p.params.get("to_revision"))
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            before = self._k_out("get", ref, "-o", "yaml", namespace=ns)
            after = self._k_out(*args, "--dry-run=server", "-o", "yaml", namespace=ns)
            diff = _with_gitops_warning(_yaml_diff(before, after, label=ref), before, p.kind)
            return DryRunResult(command=cmd_str, diff=diff)
        if p.kind == "set-resources":
            cname, _, req_limits = self._resources_plan(p, t, ref, ns)
            args = [
                "set",
                "resources",
                ref,
                "-c",
                cname,
                f"--limits={self._format_limits(req_limits)}",
            ]
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            before = self._k_out("get", ref, "-o", "yaml", namespace=ns)
            after = self._k_out(*args, "--dry-run=server", "-o", "yaml", namespace=ns)
            diff = _with_gitops_warning(_yaml_diff(before, after, label=ref), before, p.kind)
            return DryRunResult(command=cmd_str, diff=diff)
        if p.kind == "set-config":
            cm, _, _ = self._config_args(p, t, wname)
            args = self._mutate_args(p, t, wname)
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            before = self._k_out("get", f"configmap/{cm}", "-o", "yaml", namespace=ns)
            after = self._k_out(*args, "--dry-run=server", "-o", "yaml", namespace=ns)
            diff = _with_gitops_warning(
                _yaml_diff(before, after, label=f"configmap/{cm}"), before, p.kind
            )
            return DryRunResult(command=cmd_str, diff=diff)
        if p.kind == "hpa-bounds":
            hpa, _ = self._hpa_patch_spec(p, t, wname)
            args = self._mutate_args(p, t, wname)
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            before = self._k_out(
                "get", f"horizontalpodautoscaler/{hpa}", "-o", "yaml", namespace=ns
            )
            after = self._k_out(*args, "--dry-run=server", "-o", "yaml", namespace=ns)
            diff = _with_gitops_warning(
                _yaml_diff(before, after, label=f"horizontalpodautoscaler/{hpa}"), before, p.kind
            )
            return DryRunResult(command=cmd_str, diff=diff)
        if p.kind == "replay-dlq":
            job, args = self._dlq_job_args(p, t, wname)
            cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
            if "--" in args:
                idx = args.index("--")
                dry_args = [*args[:idx], "--dry-run=server", "-o", "yaml", *args[idx:]]
            else:
                dry_args = [*args, "--dry-run=server", "-o", "yaml"]
            after = self._k_out(*dry_args, namespace=ns)
            return DryRunResult(command=cmd_str, diff=_yaml_diff("", after, label=f"job/{job}"))
        args = self._mutate_args(p, t, wname)
        cmd_str = shlex.join([*kubectl_base(self.context, ns), *args])
        before = self._k_out("get", ref, "-o", "yaml", namespace=ns)
        after = self._k_out(*args, "--dry-run=server", "-o", "yaml", namespace=ns)
        diff = _with_gitops_warning(_yaml_diff(before, after, label=ref), before, p.kind)
        return DryRunResult(command=cmd_str, diff=diff)

    def _verify_rollback_target(self, wname: str, ns: str, to_revision: int | None = None) -> None:
        """Check ReplicaSet history before blind rollback; refuse single-revision or failed ones."""
        rc, out, err = self.run(
            [*kubectl_base(self.context, ns), "get", "replicasets", "-o", "json"]
        )
        if rc != 0:
            raise RuntimeError(
                f"cannot inspect ReplicaSet history for {wname}: {err.strip() or f'rc={rc}'}"
            )
        if not out.strip():
            return
        try:
            items = json.loads(out).get("items") or []
        except (json.JSONDecodeError, AttributeError):
            return
        owned: list[tuple[int, dict[str, Any]]] = []
        for rs in items:
            meta = rs.get("metadata") or {}
            owners = meta.get("ownerReferences") or []
            if not any(o.get("kind") == "Deployment" and o.get("name") == wname for o in owners):
                continue
            rev_s = (meta.get("annotations") or {}).get("deployment.kubernetes.io/revision", "")
            if rev_s.isdigit():
                owned.append((int(rev_s), rs))
        if not owned:
            return
        owned.sort(key=lambda pair: pair[0])
        if to_revision is not None:
            match = next((rs for rev, rs in owned if rev == to_revision), None)
            if match is None:
                raise RuntimeError(f"{wname} has no revision {to_revision} to roll back to")
            target_rev, target_rs = to_revision, match
        else:
            if len(owned) < 2:
                raise RuntimeError(
                    f"{wname} has only one revision ({owned[0][0]}); nothing to roll back to"
                )
            target_rev, target_rs = owned[-2]
        anns = (target_rs.get("metadata") or {}).get("annotations") or {}
        if anns.get("watchstander.io/rollback-unsafe") == "true":
            raise RuntimeError(
                f"{wname} revision {target_rev} is marked rollback-unsafe; refusing blind rollback"
            )
        conds = (target_rs.get("status") or {}).get("conditions") or []
        if any(c.get("type") == "ReplicaFailure" and c.get("status") == "True" for c in conds):
            raise RuntimeError(
                f"{wname} previous revision {target_rev} has ReplicaFailure; "
                "refusing blind rollback"
            )

    def _wait(self, ref: str, what: str, *, namespace: str | None = None) -> None:
        try:
            self._k("rollout", "status", ref, "--timeout=300s", namespace=namespace)
        except RuntimeError as e:
            raise StillConverging(f"{what} applied; rollout not finished: {e}") from e

    def __call__(self, p: Proposal) -> None:
        t, wname, ns = self._resolve_target(p, "")
        ref = self._ref(t, wname)
        if p.kind == "rollout-restart":
            self._k("rollout", "restart", ref, namespace=ns)
        elif p.kind == "rollback-deployment":
            undo_args = self._mutate_args(p, t, wname)
            self._verify_rollback_target(wname, ns, to_revision=p.params.get("to_revision"))
            before = self._revision(ref, namespace=ns)
            self._k(*undo_args, namespace=ns)
            try:
                self._wait(ref, "rollback", namespace=ns)
            finally:  # record the revisions even when the rollout is slow, so it can be undone
                after = self._revision(ref, namespace=ns)
                if before and after:
                    self._revisions[(ns, wname)] = (before, after)
            return
        elif p.kind == "delete-pod":
            pod = name_ok(str(p.params.get("pod") or ""))
            self._verify_pod_owner(pod, t, wname, ns)
            self._k("delete", f"pod/{pod}", namespace=ns)
            return
        elif p.kind in ("scale-deployment", "pause-traffic"):
            n = 0 if p.kind == "pause-traffic" else self._replicas(p, t)
            prev = self._spec_replicas(ref, namespace=ns)
            self._k("scale", ref, f"--replicas={n}", namespace=ns)
            if prev is not None:
                self._previous_replicas[(ns, wname)] = (prev, n)
        elif p.kind == "set-resources":
            cname, prev_limits, req_limits = self._resources_plan(p, t, ref, ns)
            self._previous_resources[(ns, wname)] = (cname, prev_limits, req_limits)
            self._k(
                "set",
                "resources",
                ref,
                "-c",
                cname,
                f"--limits={self._format_limits(req_limits)}",
                namespace=ns,
            )
        elif p.kind == "set-config":
            cm, key, val = self._config_args(p, t, wname)
            cm_obj = json.loads(self._k_out("get", f"configmap/{cm}", "-o", "json", namespace=ns))
            prev_val = (cm_obj.get("data") or {}).get(key)
            self._previous_config[(ns, wname, cm, key)] = prev_val
            self._k(
                "patch",
                f"configmap/{cm}",
                "--type=merge",
                "-p",
                json.dumps({"data": {key: val}}),
                namespace=ns,
            )
            self._k("rollout", "restart", ref, namespace=ns)
        elif p.kind == "replay-dlq":
            job, args = self._dlq_job_args(p, t, wname)
            self._k(*args, namespace=ns)
            try:
                self._k(
                    "wait", "--for=condition=complete", f"job/{job}", "--timeout=300s", namespace=ns
                )
            except RuntimeError as e:
                raise StillConverging(f"replay-dlq job/{job} created; still running: {e}") from e
            return
        elif p.kind == "hpa-bounds":
            hpa, spec = self._hpa_patch_spec(p, t, wname)
            cur = json.loads(
                self._k_out("get", f"horizontalpodautoscaler/{hpa}", "-o", "json", namespace=ns)
            )
            cur_spec = cur.get("spec") or {}
            self._previous_hpa[(ns, hpa)] = (
                cur_spec.get("minReplicas"),
                cur_spec.get("maxReplicas"),
            )
            self._k(
                "patch",
                f"horizontalpodautoscaler/{hpa}",
                "--type=merge",
                "-p",
                json.dumps({"spec": spec}),
                namespace=ns,
            )
            return
        else:
            raise NotImplementedError(f"no executor for {p.kind}")
        self._wait(ref, p.kind, namespace=ns)

    def rollback(self, p: Proposal) -> None:
        t, wname, ns = self._resolve_target(p, "rollback of ")
        ref = self._ref(t, wname)
        if p.kind == "rollout-restart":
            raise NothingToRollBack(f"a restart of {wname} changed no spec; nothing to undo")
        if p.kind == "delete-pod":
            raise NothingToRollBack(
                f"deleted pod of {wname} is recreated by its controller; nothing to undo"
            )
        if p.kind == "replay-dlq":
            raise NothingToRollBack(
                f"DLQ replay for {wname} moved messages; cannot be undone automatically"
            )
        if p.kind == "rollback-deployment":
            recorded = self._revisions.get((ns, wname))
            if recorded is None:
                raise RuntimeError(f"no revision recorded for {wname}; not guessing")
            before, after = recorded
            now = self._revision(ref, namespace=ns)
            if now != after:
                raise RuntimeError(
                    f"{wname} is at revision {now or '?'}, not {after}: it was rolled out "
                    "again after the agent acted, so the agent leaves it alone"
                )
            self._k("rollout", "undo", ref, f"--to-revision={before}", namespace=ns)
        elif p.kind in ("scale-deployment", "pause-traffic"):
            recorded = self._previous_replicas.get((ns, wname))
            if recorded is None:
                raise RuntimeError(f"no previous replica count recorded for {wname}")
            prev, set_to = recorded
            now = self._spec_replicas(ref, namespace=ns)
            if now != set_to:
                raise RuntimeError(
                    f"{wname} has {now if now is not None else '?'} replicas, not the "
                    f"{set_to} the agent set: someone (or an autoscaler) changed it since, so "
                    "the agent leaves it alone"
                )
            self._k("scale", ref, f"--replicas={prev}", namespace=ns)
        elif p.kind == "set-resources":
            rec = self._previous_resources.get((ns, wname))
            if rec is None:
                raise RuntimeError(f"no previous resource limits recorded for {wname}")
            cname, prev_limits, req_limits = rec
            restore_limits: dict[str, str | None] = {
                k: prev_limits.get(k) for k in set(prev_limits) | set(req_limits)
            }
            patch = json.dumps(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "containers": [
                                    {"name": cname, "resources": {"limits": restore_limits}}
                                ]
                            }
                        }
                    }
                }
            )
            self._k("patch", ref, "--type=strategic", "-p", patch, namespace=ns)
        elif p.kind == "set-config":
            cm, key, _ = self._config_args(p, t, wname)
            if (ns, wname, cm, key) not in self._previous_config:
                raise RuntimeError(f"no previous configmap value recorded for {cm}/{key}")
            prev_val = self._previous_config[(ns, wname, cm, key)]
            self._k(
                "patch",
                f"configmap/{cm}",
                "--type=merge",
                "-p",
                json.dumps({"data": {key: prev_val}}),
                namespace=ns,
            )
            self._k("rollout", "restart", ref, namespace=ns)
        elif p.kind == "hpa-bounds":
            hpa = name_ok(t.hpa or wname)
            prev_hpa = self._previous_hpa.get((ns, hpa))
            if prev_hpa is None:
                raise RuntimeError(f"no previous HPA bounds recorded for {hpa}")
            prev_min, prev_max = prev_hpa
            # Include minReplicas=None explicitly so merge patch removes an agent-added minReplicas.
            spec: dict[str, int | None] = {"minReplicas": prev_min}
            if prev_max is not None:
                spec["maxReplicas"] = prev_max
            self._k(
                "patch",
                f"horizontalpodautoscaler/{hpa}",
                "--type=merge",
                "-p",
                json.dumps({"spec": spec}),
                namespace=ns,
            )
            return
        else:
            raise NotImplementedError(f"no rollback for {p.kind}")
        self._k("rollout", "status", ref, "--timeout=300s", namespace=ns)

    def _spec_replicas(self, dep: str, *, namespace: str | None = None) -> int | None:
        try:
            n = int(self._k_out("get", dep, "-o", "jsonpath={.spec.replicas}", namespace=namespace))
        except (RuntimeError, ValueError):
            return None
        return n if n >= 0 else None

    def _revision(self, dep: str, *, namespace: str | None = None) -> str:
        try:
            return self._k_out("get", dep, "-o", _REVISION, namespace=namespace)
        except RuntimeError:
            return ""

    def _k(self, *args: str, namespace: str | None = None) -> None:
        self._k_out(*args, namespace=namespace)

    def _k_out(self, *args: str, namespace: str | None = None) -> str:
        ns = namespace or self.namespace
        rc, out, err = self.run([*kubectl_base(self.context, ns), *args])
        if rc != 0:
            raise RuntimeError(err.strip() or f"kubectl exited {rc}")
        return out.strip()


@dataclass(frozen=True)
class RbacGap:
    target: str
    verb: str
    resource: str
    detail: str
    namespace: str = ""


class RbacMismatchError(RuntimeError):
    """Startup self-check found actions allowed by the scope that cluster RBAC refuses."""

    def __init__(self, gaps: list[RbacGap]) -> None:
        self.gaps = gaps
        lines = [
            f"  {g.namespace + '/' if g.namespace else ''}{g.target}: "
            f"cannot {g.verb} {g.resource} ({g.detail})"
            for g in gaps
        ]
        super().__init__("RBAC does not match scope:\n" + "\n".join(lines))


def check_rbac(
    scope: Scope,
    *,
    context: str | None = None,
    run: Runner = _run,
) -> list[RbacGap]:
    """Run `kubectl auth can-i` for each writable target and enabled resource in the scope."""
    if scope.mode == "read-only":
        return []
    ctx = _default_context() if context is None else context
    gaps: list[RbacGap] = []
    checked: set[tuple[str, str, str]] = set()

    def verify(ns: str, target_label: str, verb: str, resource: str) -> None:
        if (ns, verb, resource) in checked:
            return
        checked.add((ns, verb, resource))
        cmd = [*kubectl_base(ctx, ns), "auth", "can-i", verb, resource]
        rc, out, err = run(cmd)
        ans = out.strip().lower()
        if rc != 0 or ans != "yes":
            gaps.append(
                RbacGap(
                    target_label, verb, resource, ans or err.strip() or f"rc={rc}", namespace=ns
                )
            )

    for t in scope.targets:
        if narrower(scope.mode, t.mode) == "read-only":
            continue
        ns = t.namespace or scope.default_namespace
        res_kind = "statefulsets" if t.kind == "StatefulSet" else "deployments"
        res = f"{res_kind}/{t.name}" if t.name is not None else res_kind
        verify(ns, t.label, "patch", res)
        if t.configmap is not None and scope.enabled("set-config") and t.allows("set-config"):
            verify(ns, t.label, "patch", f"configmaps/{t.configmap.name}")
        if t.hpa is not None and scope.enabled("hpa-bounds") and t.allows("hpa-bounds"):
            verify(ns, t.label, "patch", f"horizontalpodautoscalers/{t.hpa}")
        if t.dlq_job is not None and scope.enabled("replay-dlq") and t.allows("replay-dlq"):
            verify(ns, t.label, "create", "jobs")
        if t.actions is not None and "delete-pod" in t.actions and scope.enabled("delete-pod"):
            verify(ns, t.label, "delete", "pods")
    return gaps


def firing_pages(signals: Signals) -> frozenset[str]:
    """Page alerts firing *or pending* right now; recovery checks treat these as already known.

    Pending counts: one fault often raises several symptoms, and the second one may still be
    inside its `for:` window when the first one pages. Seen live: postgres-latency paged on
    OrderApiErrors while OrderApiSlow was pending; it fired a minute later and, counted as a new
    page caused by the fix, failed a recovery that was in fact under way.
    """
    try:
        alerts = signals._get(f"{signals.prometheus}/api/v1/alerts", {})["data"]["alerts"]
    except Exception:
        return frozenset()
    return frozenset(
        a.get("labels", {}).get("alertname", "")
        for a in alerts
        if a.get("state") in ("firing", "pending") and a.get("labels", {}).get("severity") == "page"
    ) - {""}


@dataclass
class AlertRecoveryChecker:
    signals: Signals
    alert: str
    poll_seconds: float = 5.0
    timeout_seconds: float = 120.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    initial_firing: frozenset[str] = frozenset()

    def __call__(self, p: Proposal) -> bool:
        del p
        deadline = self.clock() + self.timeout_seconds
        known = self.initial_firing | {self.alert}
        while True:
            alerts = self.signals._get(f"{self.signals.prometheus}/api/v1/alerts", {})["data"][
                "alerts"
            ]
            firing = [a for a in alerts if a.get("state") == "firing"]
            firing_names = {a.get("labels", {}).get("alertname", "") for a in firing}
            firing_pages = {
                a.get("labels", {}).get("alertname", "")
                for a in firing
                if a.get("labels", {}).get("severity") == "page"
            }
            if any(name and name not in known for name in firing_pages):
                return False
            if self.alert not in firing_names:
                return True
            remaining = deadline - self.clock()
            if remaining <= 0:
                return False
            self.sleep(min(self.poll_seconds, remaining))
