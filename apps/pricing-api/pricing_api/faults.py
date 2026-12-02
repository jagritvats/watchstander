"""The pricing API's fault switches. Same contract as the JVM services' fault-kit.

The panel answers only when OPS_PANEL_ENABLED is true and the caller presents OPS_PANEL_TOKEN, and a
refused call gets a 404 so a locked panel looks like no panel. Nothing here logs: an agent under
test must find a fault by its symptoms, not by reading "fault enabled" in the logs.
"""

from __future__ import annotations

import hmac
import os
import threading
from dataclasses import dataclass

from fastapi import APIRouter, Header, HTTPException, Response

#: LATENCY: intensity = extra milliseconds per /fx request.
#: ERRORS: intensity = percent of /fx requests that fail with a 500.
CATALOG = frozenset({"LATENCY", "ERRORS"})


@dataclass(frozen=True)
class Setting:
    enabled: bool
    intensity: int


OFF = Setting(False, 0)


class FaultRegistry:
    def __init__(self, catalog: frozenset[str] = CATALOG) -> None:
        self._catalog = catalog
        self._settings: dict[str, Setting] = {}
        self._lock = threading.Lock()

    def get(self, fault: str) -> Setting:
        self._require(fault)
        with self._lock:
            return self._settings.get(fault, OFF)

    def enable(self, fault: str, intensity: int) -> None:
        self._require(fault)
        if intensity < 1:
            raise ValueError("intensity must be at least 1")
        with self._lock:
            self._settings[fault] = Setting(True, intensity)

    def disable(self, fault: str) -> None:
        self._require(fault)
        with self._lock:
            self._settings.pop(fault, None)

    def reset(self) -> None:
        with self._lock:
            self._settings.clear()

    def snapshot(self) -> dict[str, Setting]:
        with self._lock:
            return dict(self._settings)

    def _require(self, fault: str) -> None:
        if fault not in self._catalog:
            raise KeyError(f"unknown fault: {fault}")


def panel(
    registry: FaultRegistry, *, enabled: bool | None = None, token: str | None = None
) -> APIRouter:
    if enabled is None:
        enabled = os.environ.get("OPS_PANEL_ENABLED", "false").lower() == "true"
    token = os.environ.get("OPS_PANEL_TOKEN", "") if token is None else token
    unlocked = enabled and bool(token.strip())
    router = APIRouter(prefix="/admin/faults", include_in_schema=False)

    def guard(presented: str | None) -> None:
        if not (unlocked and presented and hmac.compare_digest(presented.encode(), token.encode())):
            raise HTTPException(status_code=404)

    @router.get("")
    def list_faults(x_fault_token: str | None = Header(default=None)) -> dict[str, dict]:
        guard(x_fault_token)
        snapshot = registry.snapshot()
        return {k: {"enabled": v.enabled, "intensity": v.intensity} for k, v in snapshot.items()}

    @router.post("/{fault}", status_code=204)
    def enable(
        fault: str, intensity: int = 1, x_fault_token: str | None = Header(default=None)
    ) -> Response:
        guard(x_fault_token)
        if fault not in CATALOG or intensity < 1:
            raise HTTPException(status_code=400)
        registry.enable(fault, intensity)
        return Response(status_code=204)

    @router.delete("/{fault}", status_code=204)
    def disable(fault: str, x_fault_token: str | None = Header(default=None)) -> Response:
        guard(x_fault_token)
        if fault not in CATALOG:
            raise HTTPException(status_code=400)
        registry.disable(fault)
        return Response(status_code=204)

    @router.delete("", status_code=204)
    def reset(x_fault_token: str | None = Header(default=None)) -> Response:
        guard(x_fault_token)
        registry.reset()
        return Response(status_code=204)

    return router
