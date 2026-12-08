"""Carries out actions the policy allowed. The only code in the agent that changes the cluster.

It re-checks the catalog itself (defence in depth: a bug that skipped `policy.decide` still
cannot purge a topic from here), and supports exactly the tier 1-2 kinds that have a kubectl form.

Undo is exact: a rollback goes back to the revision recorded before the action, and refuses if
anyone else rolled the deployment out in between. A restart changes no spec, so it has nothing to
undo; `NothingToRollBack` says so and a person takes over.
"""

from __future__ import annotations

import difflib
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import yaml

from .loop import NothingToRollBack, Proposal
from .policy import CATALOG
from .scope import DEFAULT_SCOPE, Scope
from .tools.kube import Runner, _default_context, _run, kubectl_base, name_ok
from .tools.signals import Signals

#: The kinds this executor can carry out. The policy denies the rest, so no one approves them.
SUPPORTED = frozenset({"rollout-restart", "rollback-deployment", "scale-deployment"})
_REVISION = r"jsonpath={.metadata.annotations.deployment\.kubernetes\.io/revision}"
_VOLATILE_META = frozenset(
    {"managedFields", "resourceVersion", "uid", "generation", "creationTimestamp", "selfLink"}
)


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


@dataclass
class KubeExecutor:
    context: str = field(default_factory=_default_context)
    namespace: str = "shop"
    run: Runner = field(default=_run)
    #: For scale-deployment without a proposed count, the replica count to set.
    replicas: int = 2
    supported: frozenset[str] = SUPPORTED
    #: Re-checked here (defence in depth): only the scope's targets, never tier 3.
    scope: Scope = DEFAULT_SCOPE
    _previous_replicas: dict[str, int] = field(default_factory=dict, repr=False)
    #: target -> (revision before the rollback, revision it produced)
    _revisions: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)

    def _guard(self, p: Proposal, what: str) -> str:
        t = self.scope.target(p.target)
        tier = max(CATALOG.get(p.kind, 99), self.scope.tier_of(p.kind))
        if tier >= 3 or t is None or not t.allows(p.kind):
            raise PermissionError(f"refusing {what}{p.kind} on {p.target}")
        return f"deployment/{name_ok(t.name)}"

    def _replicas(self, p: Proposal) -> int:
        bounds = self.scope.target(p.target).replicas  # type: ignore[union-attr]
        wanted = p.params.get("replicas", self.replicas)
        return max(bounds.min, min(int(wanted), bounds.max))

    def _mutate_args(self, p: Proposal, dep: str) -> list[str]:
        if p.kind == "rollout-restart":
            return ["rollout", "restart", dep]
        if p.kind == "rollback-deployment":
            return ["rollout", "undo", dep]
        if p.kind == "scale-deployment":
            return ["scale", dep, f"--replicas={self._replicas(p)}"]
        raise NotImplementedError(f"no executor for {p.kind}")

    def command(self, p: Proposal) -> str:
        dep = self._guard(p, "")
        return shlex.join([*kubectl_base(self.context, self.namespace), *self._mutate_args(p, dep)])

    def dry_run(self, p: Proposal) -> DryRunResult:
        dep = self._guard(p, "dry-run of ")
        args = self._mutate_args(p, dep)
        cmd_str = shlex.join([*kubectl_base(self.context, self.namespace), *args])
        before = self._k_out("get", dep, "-o", "yaml")
        after = self._k_out(*args, "--dry-run=server", "-o", "yaml")
        return DryRunResult(command=cmd_str, diff=_yaml_diff(before, after, label=dep))

    def __call__(self, p: Proposal) -> None:
        dep = self._guard(p, "")
        if p.kind == "rollout-restart":
            self._k("rollout", "restart", dep)
        elif p.kind == "rollback-deployment":
            before = self._revision(dep)
            self._k("rollout", "undo", dep)
            self._k("rollout", "status", dep, "--timeout=300s")
            after = self._revision(dep)
            if before and after:
                self._revisions[p.target] = (before, after)  # type: ignore[index]
            return
        elif p.kind == "scale-deployment":
            try:
                prev = int(self._k_out("get", dep, "-o", "jsonpath={.spec.replicas}"))
            except (RuntimeError, ValueError):
                prev = None
            if prev is not None and prev >= 0:
                self._previous_replicas[p.target] = prev  # type: ignore[index]
            self._k("scale", dep, f"--replicas={self._replicas(p)}")
        else:
            raise NotImplementedError(f"no executor for {p.kind}")
        self._k("rollout", "status", dep, "--timeout=300s")

    def rollback(self, p: Proposal) -> None:
        dep = self._guard(p, "rollback of ")
        if p.kind == "rollout-restart":
            raise NothingToRollBack(f"a restart of {p.target} changed no spec; nothing to undo")
        if p.kind == "rollback-deployment":
            recorded = self._revisions.get(p.target)  # type: ignore[arg-type]
            if recorded is None:
                raise RuntimeError(f"no revision recorded for {p.target}; not guessing")
            before, after = recorded
            now = self._revision(dep)
            if now != after:
                raise RuntimeError(
                    f"{p.target} is at revision {now or '?'}, not {after}: it was rolled out "
                    "again after the agent acted, so the agent leaves it alone"
                )
            self._k("rollout", "undo", dep, f"--to-revision={before}")
        elif p.kind == "scale-deployment":
            prev = self._previous_replicas.get(p.target)  # type: ignore[arg-type]
            if prev is None:
                raise RuntimeError(f"no previous replica count recorded for {p.target}")
            self._k("scale", dep, f"--replicas={prev}")
        else:
            raise NotImplementedError(f"no rollback for {p.kind}")
        self._k("rollout", "status", dep, "--timeout=300s")

    def _revision(self, dep: str) -> str:
        try:
            return self._k_out("get", dep, "-o", _REVISION)
        except RuntimeError:
            return ""

    def _k(self, *args: str) -> None:
        self._k_out(*args)

    def _k_out(self, *args: str) -> str:
        rc, out, err = self.run([*kubectl_base(self.context, self.namespace), *args])
        if rc != 0:
            raise RuntimeError(err.strip() or f"kubectl exited {rc}")
        return out.strip()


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
