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

from .base import Tool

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
    run: Runner = field(default=_run)
    #: Readable kinds: a subset of KINDS, set by the scope's read.kinds.
    kinds: tuple[str, ...] = KINDS

    def __post_init__(self) -> None:
        bad = [k for k in self.kinds if k not in KINDS]
        if bad:
            raise ValueError(f"not readable: {bad}")

    def _kubectl(self, *args: str) -> str:
        cmd = [*kubectl_base(self.context, self.namespace), *args]
        rc, out, err = self.run(cmd)
        if rc != 0:
            raise RuntimeError(err.strip() or f"kubectl exited {rc}")
        return out.strip() or "(no output)"

    def get(self, kind: str, name: str | None = None) -> str:
        if kind not in self.kinds:
            raise ValueError(f"kind must be one of {', '.join(self.kinds)}")
        if kind == "events":
            out = self._kubectl("get", "events", "--sort-by=.lastTimestamp")
            lines = out.splitlines()
            return "\n".join(lines[:1] + lines[1:][-40:])
        args = ["get", kind] + ([name_ok(name)] if name else []) + ["-o", "wide"]
        return self._kubectl(*args)

    def describe(self, kind: str, name: str) -> str:
        if kind not in self.kinds or kind == "events":
            names = ", ".join(k for k in self.kinds if k != "events")
            raise ValueError(f"kind must be one of {names}")
        return self._kubectl("describe", kind, name_ok(name))

    def pod_logs(
        self, target: str, tail: int = 200, previous: bool = False, grep: str | None = None
    ) -> str:
        if target.startswith("deployment/"):
            ref = "deployment/" + name_ok(target.removeprefix("deployment/"))
        else:
            ref = name_ok(target)
        args = ["logs", ref, f"--tail={max(1, min(tail, 1000))}"]
        if previous:
            args.append("--previous")
        out = self._kubectl(*args)
        if grep:
            needle = grep.lower()
            kept = [line for line in out.splitlines() if needle in line.lower()]
            return "\n".join(kept) if kept else f"no lines containing {grep!r} in the last {tail}"
        return out

    def deploy_history(self, deployment: str) -> str:
        dep = name_ok(deployment)
        history = self._kubectl("rollout", "history", f"deployment/{dep}")
        revisions = [int(m.group(1)) for m in re.finditer(r"^(\d+)\s", history, re.M)]
        if len(revisions) < 2:
            return history + "\n(only one revision: nothing has been rolled out since creation)"
        prev, cur = revisions[-2], revisions[-1]
        a = self._kubectl("rollout", "history", f"deployment/{dep}", f"--revision={prev}")
        b = self._kubectl("rollout", "history", f"deployment/{dep}", f"--revision={cur}")
        diff = difflib.unified_diff(
            _template(a), _template(b), f"revision {prev}", f"revision {cur}", lineterm="", n=1
        )
        return (
            history
            + f"\nchanges from revision {prev} to {cur}:\n"
            + ("\n".join(diff) or "(no template change)")
        )

    def top(self) -> str:
        return self._kubectl("top", "pods")

    def tools(self) -> list[Tool]:
        s, i, b = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
        kind = {"type": "string", "enum": list(self.kinds)}
        return [
            Tool(
                "k8s_get",
                f"kubectl get (wide) for a kind in the {self.namespace} namespace; 'events' "
                "returns the latest 40 events.",
                {"kind": kind, "name": s},
                ("kind",),
                self.get,
            ),
            Tool(
                "k8s_describe",
                "kubectl describe one resource: status, conditions, restarts, last state, "
                "recent events.",
                {"kind": kind, "name": s},
                ("kind", "name"),
                self.describe,
            ),
            Tool(
                "pod_logs",
                "Container logs for a pod or 'deployment/<name>'. previous=true reads the "
                "crashed container. grep filters lines.",
                {"target": s, "tail": i, "previous": b, "grep": s},
                ("target",),
                self.pod_logs,
            ),
            Tool(
                "deploy_history",
                "Rollout history of a deployment and the pod-template diff between the last two "
                "revisions.",
                {"deployment": s},
                ("deployment",),
                self.deploy_history,
            ),
            Tool("pod_resources", "CPU and memory use per pod (kubectl top).", {}, (), self.top),
        ]


def _template(rollout_revision: str) -> list[str]:
    """The pod template part of `rollout history --revision`, without the revision header."""
    lines = rollout_revision.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith("Pod Template"):
            return [ln.rstrip() for ln in lines[idx:]]
    return [ln.rstrip() for ln in lines[1:]]
