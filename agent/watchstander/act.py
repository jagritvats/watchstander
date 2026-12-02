"""Carries out actions the policy allowed. The only code in the agent that changes the cluster.

It re-checks the catalog itself (defence in depth: a bug that skipped `policy.decide` still
cannot purge a topic from here), and supports exactly the tier 1-2 kinds that have a kubectl form.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .loop import Proposal
from .policy import CATALOG, TARGETS
from .tools.kube import Runner, _default_context, _run, kubectl_base, name_ok
from .tools.signals import Signals

MAX_REPLICAS = 6


@dataclass
class KubeExecutor:
    context: str = field(default_factory=_default_context)
    namespace: str = "shop"
    run: Runner = field(default=_run)
    #: For scale-deployment, the replica count to set (the agent proposes; a human approves).
    replicas: int = 2
    _previous_replicas: dict[str, int] = field(default_factory=dict, repr=False)

    def __call__(self, p: Proposal) -> None:
        if CATALOG.get(p.kind, 99) >= 3 or p.target is None or p.target not in TARGETS:
            raise PermissionError(f"refusing {p.kind} on {p.target}")
        dep = f"deployment/{name_ok(p.target)}"
        if p.kind == "rollout-restart":
            self._k("rollout", "restart", dep)
        elif p.kind == "rollback-deployment":
            self._k("rollout", "undo", dep)
        elif p.kind == "scale-deployment":
            try:
                prev = int(self._k_out("get", dep, "-o", "jsonpath={.spec.replicas}"))
            except (RuntimeError, ValueError):
                prev = None
            if prev is not None and prev >= 0:
                self._previous_replicas[p.target] = prev
            self._k("scale", dep, f"--replicas={max(0, min(self.replicas, MAX_REPLICAS))}")
        else:
            raise NotImplementedError(f"no executor for {p.kind}")
        self._k("rollout", "status", dep, "--timeout=300s")

    def rollback(self, p: Proposal) -> None:
        if CATALOG.get(p.kind, 99) >= 3 or p.target is None or p.target not in TARGETS:
            raise PermissionError(f"refusing rollback of {p.kind} on {p.target}")
        dep = f"deployment/{name_ok(p.target)}"
        if p.kind in {"rollback-deployment", "rollout-restart"}:
            self._k("rollout", "undo", dep)
        elif p.kind == "scale-deployment":
            prev = self._previous_replicas.get(p.target)
            if prev is None:
                raise RuntimeError(f"no previous replica count recorded for {p.target}")
            self._k("scale", dep, f"--replicas={prev}")
        else:
            raise NotImplementedError(f"no rollback for {p.kind}")
        self._k("rollout", "status", dep, "--timeout=300s")

    def _k(self, *args: str) -> None:
        self._k_out(*args)

    def _k_out(self, *args: str) -> str:
        rc, out, err = self.run([*kubectl_base(self.context, self.namespace), *args])
        if rc != 0:
            raise RuntimeError(err.strip() or f"kubectl exited {rc}")
        return out.strip()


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
