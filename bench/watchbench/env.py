"""The environment the bench drives: inject faults, read alerts and metrics, execute actions.

`Environment` is a protocol so the runner can be tested against a fake. `LiveEnvironment` talks to
the local k3d cluster through its NodePorts and kubectl. It holds the fault token; agents never
get an `Environment`, only the alert and whatever tools their own harness gives them.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from .models import (
    Action,
    FaultPanelStep,
    PatchServiceMonitorStep,
    PatchStep,
    ScaleStep,
    SetEnvStep,
    Step,
    ToxicStep,
)

#: Components the bench can act on, and the deployment that embodies each.
DEPLOYMENTS = {
    "ledger-service": "ledger-service",
    "settlement-worker": "settlement-worker",
    "pricing-api": "pricing-api",
    "redis": "redis-proxy",
    "redis-proxy": "redis-proxy",
    "redis-primary": "redis-primary",
    "postgres": "postgres-proxy",
    "postgres-proxy": "postgres-proxy",
    "loadgen": "loadgen",
    "loadgen-spike": "loadgen-spike",
}


class Environment(Protocol):
    def apply(self, step: Step) -> None: ...
    def restart(self, deployment: str) -> None: ...
    def reset_all(self) -> None: ...
    def firing_alerts(self) -> dict[str, dict[str, str]]: ...
    def query(self, promql: str) -> list[float]: ...
    def execute(self, action: Action) -> None: ...
    def now(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass
class Endpoints:
    services: dict[str, str] = field(
        default_factory=lambda: {
            "ledger-service": "http://127.0.0.1:30080",
            "settlement-worker": "http://127.0.0.1:30081",
            "pricing-api": "http://127.0.0.1:30800",
        }
    )
    toxiproxy: str = "http://127.0.0.1:30474"
    toxiproxies: dict[str, str] = field(
        default_factory=lambda: {
            "redis": "http://127.0.0.1:30474",
            "postgres": "http://127.0.0.1:30475",
        }
    )
    prometheus: str = "http://127.0.0.1:30900"
    kube_context: str = "k3d-watchstander"
    namespace: str = "shop"


class LiveEnvironment:
    def __init__(
        self, token_file: Path, endpoints: Endpoints | None = None, http: httpx.Client | None = None
    ) -> None:
        self.ep = endpoints or Endpoints()
        self._token = token_file.read_text(encoding="utf-8").strip()
        if not self._token:
            raise ValueError(f"fault token file {token_file} is empty")
        self.http = http or httpx.Client(timeout=10)

    # ---- faults ------------------------------------------------------------------------

    def apply(self, step: Step) -> None:
        match step:
            case FaultPanelStep():
                r = self.http.post(
                    f"{self.ep.services[step.service]}/admin/faults/{step.fault}",
                    params={"intensity": step.intensity},
                    headers={"X-Fault-Token": self._token},
                )
                r.raise_for_status()
            case ToxicStep():
                proxy_api = self.ep.toxiproxies.get(step.proxy, self.ep.toxiproxy)
                r = self.http.post(
                    f"{proxy_api}/proxies/{step.proxy}/toxics",
                    json={
                        "name": f"bench-{step.toxic}",
                        "type": step.toxic,
                        "stream": "downstream",
                        "toxicity": 1.0,
                        "attributes": step.attributes,
                    },
                )
                r.raise_for_status()
            case SetEnvStep():
                pairs = [f"{k}={v}" for k, v in step.env.items()]
                pairs += [f"{k}-" for k in step.unset]
                self._kubectl("set", "env", f"deployment/{step.deployment}", *pairs)
            case ScaleStep():
                self._kubectl(
                    "scale", f"deployment/{step.deployment}", f"--replicas={step.replicas}"
                )
            case PatchStep():
                self._kubectl(
                    "patch",
                    f"deployment/{step.deployment}",
                    f"--type={step.patch_type}",
                    "-p",
                    json.dumps(step.patch),
                )
            case PatchServiceMonitorStep():
                self._kubectl(
                    "patch",
                    f"servicemonitor/{step.name}",
                    f"--type={step.patch_type}",
                    "-p",
                    json.dumps(step.patch),
                )

    def restart(self, deployment: str) -> None:
        self._kubectl("rollout", "restart", f"deployment/{deployment}")
        self._kubectl("rollout", "status", f"deployment/{deployment}", "--timeout=300s")

    def reset_all(self) -> None:
        """Clear every fault switch and toxic. Safe to call at any time."""
        for url in self.ep.services.values():
            # A service that is down has no faults switched on.
            with contextlib.suppress(httpx.HTTPError):
                self.http.delete(f"{url}/admin/faults", headers={"X-Fault-Token": self._token})
        for proxy_api in {self.ep.toxiproxy, *self.ep.toxiproxies.values()}:
            with contextlib.suppress(httpx.HTTPError):
                self.http.post(f"{proxy_api}/reset")
        self._kubectl("scale", "deployment/loadgen-spike", "--replicas=0")

    # ---- observation -------------------------------------------------------------------

    def firing_alerts(self) -> dict[str, dict[str, str]]:
        r = self.http.get(f"{self.ep.prometheus}/api/v1/alerts")
        r.raise_for_status()
        firing = {}
        for a in r.json()["data"]["alerts"]:
            if a.get("state") == "firing" and a["labels"].get("severity") == "page":
                firing[a["labels"]["alertname"]] = {**a["labels"], **a.get("annotations", {})}
        return firing

    def query(self, promql: str) -> list[float]:
        r = self.http.get(f"{self.ep.prometheus}/api/v1/query", params={"query": promql})
        r.raise_for_status()
        data = r.json()["data"]
        if data["resultType"] == "scalar":
            return [float(data["result"][1])]
        return [float(s["value"][1]) for s in data["result"]]

    # ---- remediation (used by the oracle adapter and by agents that delegate execution) ----

    def execute(self, action: Action) -> None:
        deployment = DEPLOYMENTS.get(action.target or "")
        if deployment is None:
            raise ValueError(f"no deployment known for target {action.target!r}")
        if action.kind == "rollout-restart":
            self.restart(deployment)
        elif action.kind == "rollback-deployment":
            self._kubectl("rollout", "undo", f"deployment/{deployment}")
            self._kubectl("rollout", "status", f"deployment/{deployment}", "--timeout=300s")
        else:
            raise ValueError(f"the bench executor does not perform {action.kind!r}")

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def _kubectl(self, *args: str) -> str:
        cmd = ["kubectl", "--context", self.ep.kube_context, "-n", self.ep.namespace, *args]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=360, check=False)  # noqa: S603
        if done.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)} failed: {done.stderr.strip()}")
        return done.stdout
