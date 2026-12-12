"""Read-only Kubernetes tools, fixed to one context and namespace.

kubectl runs with an argument list (no shell). Only read verbs exist here, secrets are never
readable, and names are validated so a model cannot smuggle in flags.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field

from .base import Observation, Tool

KINDS = (
    "pods",
    "deployments",
    "replicasets",
    "statefulsets",
    "services",
    "endpoints",
    "events",
    "configmaps",
    "kafkas",
    "kafkatopics",
    "kafkanodepools",
)
_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")

Runner = Callable[[list[str]], tuple[int, str, str]]


_KUBECTL_TIMEOUT = re.compile(r"^--timeout=(\d+)s$")


def _run(args: list[str]) -> tuple[int, str, str]:
    """Run kubectl. The process may run as long as its own --timeout asks (rollout status waits
    up to 300 s), plus a margin; a process timeout comes back as exit 124, not an exception."""
    waits = [int(m.group(1)) for a in args if (m := _KUBECTL_TIMEOUT.match(a))]
    limit = max([60, *(w + 30 for w in waits)])
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=limit, check=False)  # noqa: S603
    except subprocess.TimeoutExpired:
        return 124, "", f"kubectl did not finish within {limit}s"
    return done.returncode, done.stdout, done.stderr


def name_ok(name: str) -> str:
    if not _NAME.match(name):
        raise ValueError(f"not a valid resource name: {name!r}")
    return name


def kubectl_base(context: str, namespace: str) -> list[str]:
    """In-cluster (empty context) kubectl uses the pod's service account."""
    return ["kubectl", *(["--context", context] if context else []), "-n", namespace]


def _default_context() -> str:
    return os.environ.get("WATCHSTANDER_KUBE_CONTEXT", "k3d-watchstander")


@dataclass
class Kube:
    context: str = field(default_factory=_default_context)
    namespace: str = "shop"
    #: Additional namespaces when guarding several; defaults to `(namespace,)`.
    namespaces: tuple[str, ...] = ()
    run: Runner = field(default=_run)
    #: Readable kinds: a subset of KINDS, set by the scope's read.kinds.
    kinds: tuple[str, ...] = KINDS

    def __post_init__(self) -> None:
        bad = [k for k in self.kinds if k not in KINDS]
        if bad:
            raise ValueError(f"not readable: {bad}")

    @property
    def all_namespaces(self) -> tuple[str, ...]:
        return self.namespaces if self.namespaces else (self.namespace,)

    def _resolve_ns(self, namespace: str | None) -> str:
        allowed = self.all_namespaces
        if namespace is None:
            return allowed[0]
        if namespace not in allowed:
            raise ValueError(f"namespace {namespace!r} is not in scope ({', '.join(allowed)})")
        return namespace

    def _kubectl(self, *args: str, namespace: str | None = None) -> str:
        ns = self._resolve_ns(namespace)
        cmd = [*kubectl_base(self.context, ns), *args]
        rc, out, err = self.run(cmd)
        if rc != 0:
            raise RuntimeError(err.strip() or f"kubectl exited {rc}")
        return out.strip() or "(no output)"

    def get(self, kind: str, name: str | None = None, namespace: str | None = None) -> str:
        if kind not in self.kinds:
            raise ValueError(f"kind must be one of {', '.join(self.kinds)}")
        if kind == "events":
            out = self._kubectl("get", "events", "--sort-by=.lastTimestamp", namespace=namespace)
            lines = out.splitlines()
            return "\n".join(lines[:1] + lines[1:][-40:])
        args = ["get", kind] + ([name_ok(name)] if name else []) + ["-o", "wide"]
        return self._kubectl(*args, namespace=namespace)

    def describe(self, kind: str, name: str, namespace: str | None = None) -> str:
        if kind not in self.kinds or kind == "events":
            names = ", ".join(k for k in self.kinds if k != "events")
            raise ValueError(f"kind must be one of {names}")
        return self._kubectl("describe", kind, name_ok(name), namespace=namespace)

    def pod_logs(
        self,
        target: str,
        tail: int = 200,
        previous: bool = False,
        grep: str | None = None,
        namespace: str | None = None,
    ) -> str:
        if target.startswith("deployment/"):
            ref = "deployment/" + name_ok(target.removeprefix("deployment/"))
        else:
            ref = name_ok(target)
        args = ["logs", ref, f"--tail={max(1, min(tail, 1000))}"]
        if previous:
            args.append("--previous")
        out = self._kubectl(*args, namespace=namespace)
        if grep:
            needle = grep.lower()
            lines = [] if out == "(no output)" else out.splitlines()
            kept = [line for line in lines if needle in line.lower()]
            if kept:
                return "\n".join(kept)
            if not lines:
                return Observation(
                    f"no lines containing {grep!r}: UNVERIFIED, the pod returned no log lines at "
                    "all, so this proves nothing",
                    unverified=True,
                )
            return f"no lines containing {grep!r} in the last {len(lines)} lines read"
        return out

    def deploy_history(self, deployment: str, namespace: str | None = None) -> str:
        dep = name_ok(deployment)
        history = self._kubectl("rollout", "history", f"deployment/{dep}", namespace=namespace)
        revisions = [int(m.group(1)) for m in re.finditer(r"^(\d+)\s", history, re.M)]
        if len(revisions) < 2:
            return history + "\n(only one revision: nothing has been rolled out since creation)"
        prev, cur = revisions[-2], revisions[-1]
        a = self._kubectl(
            "rollout", "history", f"deployment/{dep}", f"--revision={prev}", namespace=namespace
        )
        b = self._kubectl(
            "rollout", "history", f"deployment/{dep}", f"--revision={cur}", namespace=namespace
        )
        diff = difflib.unified_diff(
            _template(a), _template(b), f"revision {prev}", f"revision {cur}", lineterm="", n=1
        )
        return (
            history
            + f"\nchanges from revision {prev} to {cur}:\n"
            + ("\n".join(diff) or "(no template change)")
        )

    def top(self, namespace: str | None = None) -> str:
        return self._kubectl("top", "pods", namespace=namespace)

    def tools(self) -> list[Tool]:
        s, i, b = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
        kind = {"type": "string", "enum": list(self.kinds)}
        multi = len(self.all_namespaces) > 1
        ns_param = (
            {"namespace": {"type": "string", "enum": list(self.all_namespaces)}} if multi else {}
        )
        ns_desc = (
            f"namespaces {', '.join(self.all_namespaces)}"
            if multi
            else f"the {self.all_namespaces[0]} namespace"
        )
        if multi:
            get_fn = self.get
            describe_fn = self.describe
            logs_fn = self.pod_logs
            history_fn = self.deploy_history
            top_fn = self.top
        else:

            def get_fn(kind: str, name: str | None = None) -> str:
                return self.get(kind, name)

            def describe_fn(kind: str, name: str) -> str:
                return self.describe(kind, name)

            def logs_fn(
                target: str, tail: int = 200, previous: bool = False, grep: str | None = None
            ) -> str:
                return self.pod_logs(target, tail=tail, previous=previous, grep=grep)

            def history_fn(deployment: str) -> str:
                return self.deploy_history(deployment)

            def top_fn() -> str:
                return self.top()

        return [
            Tool(
                "k8s_get",
                f"kubectl get (wide) for a kind in {ns_desc}; 'events' "
                "returns the latest 40 events.",
                {"kind": kind, "name": s, **ns_param},
                ("kind",),
                get_fn,
            ),
            Tool(
                "k8s_describe",
                "kubectl describe one resource: status, conditions, restarts, last state, "
                "recent events.",
                {"kind": kind, "name": s, **ns_param},
                ("kind", "name"),
                describe_fn,
            ),
            Tool(
                "pod_logs",
                "Container logs for a pod or 'deployment/<name>'. previous=true reads the "
                "crashed container. grep filters lines.",
                {"target": s, "tail": i, "previous": b, "grep": s, **ns_param},
                ("target",),
                logs_fn,
            ),
            Tool(
                "deploy_history",
                "Rollout history of a deployment and the pod-template diff between the last two "
                "revisions.",
                {"deployment": s, **ns_param},
                ("deployment",),
                history_fn,
            ),
            Tool(
                "pod_resources",
                "CPU and memory use per pod (kubectl top).",
                {**ns_param},
                (),
                top_fn,
            ),
        ]


def _template(rollout_revision: str) -> list[str]:
    """The pod template part of `rollout history --revision`, without the revision header."""
    lines = rollout_revision.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith("Pod Template"):
            return [ln.rstrip() for ln in lines[idx:]]
    return [ln.rstrip() for ln in lines[1:]]
