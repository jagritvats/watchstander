"""Carries out actions the policy allowed. The only code in the agent that changes the cluster.

It re-checks the catalog itself (defence in depth: a bug that skipped `policy.decide` still
cannot purge a topic from here), and supports exactly the tier 1-2 kinds that have a kubectl form.

Undo is exact: a rollback goes back to the revision recorded before the action, and refuses if
anyone else rolled the deployment out in between. A restart changes no spec, so it has nothing to
undo; `NothingToRollBack` says so and a person takes over.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .loop import NothingToRollBack, Proposal, StillConverging
from .policy import CATALOG
from .scope import DEFAULT_SCOPE, Scope
from .tools.kube import Runner, _default_context, _run, kubectl_base, name_ok
from .tools.signals import Signals

#: The kinds this executor can carry out. The policy denies the rest, so no one approves them.
SUPPORTED = frozenset({"rollout-restart", "rollback-deployment", "scale-deployment"})
_REVISION = r"jsonpath={.metadata.annotations.deployment\.kubernetes\.io/revision}"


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
    #: target -> (replicas before the scale, replicas the agent set)
    _previous_replicas: dict[str, tuple[int, int]] = field(default_factory=dict, repr=False)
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
        if wanted is None:
            raise ValueError(f"scale-deployment on {p.target} needs a replica count")
        return max(bounds.min, min(int(wanted), bounds.max))

    def _wait(self, dep: str, what: str) -> None:
        try:
            self._k("rollout", "status", dep, "--timeout=300s")
        except RuntimeError as e:
            raise StillConverging(f"{what} applied; rollout not finished: {e}") from e

    def __call__(self, p: Proposal) -> None:
        dep = self._guard(p, "")
        if p.kind == "rollout-restart":
            self._k("rollout", "restart", dep)
        elif p.kind == "rollback-deployment":
            before = self._revision(dep)
            self._k("rollout", "undo", dep)
            try:
                self._wait(dep, "rollback")
            finally:  # record the revisions even when the rollout is slow, so it can be undone
                after = self._revision(dep)
                if before and after:
                    self._revisions[p.target] = (before, after)  # type: ignore[index]
            return
        elif p.kind == "scale-deployment":
            n = self._replicas(p)
            prev = self._spec_replicas(dep)
            self._k("scale", dep, f"--replicas={n}")
            if prev is not None:
                self._previous_replicas[p.target] = (prev, n)  # type: ignore[index]
        else:
            raise NotImplementedError(f"no executor for {p.kind}")
        self._wait(dep, p.kind)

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
            recorded = self._previous_replicas.get(p.target)  # type: ignore[arg-type]
            if recorded is None:
                raise RuntimeError(f"no previous replica count recorded for {p.target}")
            prev, set_to = recorded
            now = self._spec_replicas(dep)
            if now != set_to:
                raise RuntimeError(
                    f"{p.target} has {now if now is not None else '?'} replicas, not the "
                    f"{set_to} the agent set: someone (or an autoscaler) changed it since, so "
                    "the agent leaves it alone"
                )
            self._k("scale", dep, f"--replicas={prev}")
        else:
            raise NotImplementedError(f"no rollback for {p.kind}")
        self._k("rollout", "status", dep, "--timeout=300s")

    def _spec_replicas(self, dep: str) -> int | None:
        try:
            n = int(self._k_out("get", dep, "-o", "jsonpath={.spec.replicas}"))
        except (RuntimeError, ValueError):
            return None
        return n if n >= 0 else None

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
