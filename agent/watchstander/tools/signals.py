"""Read-only tools over the observability stack: Prometheus, Loki, Tempo.

Results are summarised before the model sees them (a range query becomes first/min/max/last per
series), because raw dumps burn tokens without adding evidence.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .base import Tool

NOISY_LABELS = {"endpoint", "instance", "prometheus", "job", "service", "container", "namespace"}


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


_TRACE_ID = re.compile(r"^(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{32})$")


@dataclass
class Signals:
    """Defaults reach the local k3d cluster's NodePorts; in-cluster, set WATCHSTANDER_* env."""

    prometheus: str = field(
        default_factory=lambda: _env("WATCHSTANDER_PROMETHEUS", "http://127.0.0.1:30900")
    )
    loki: str = field(default_factory=lambda: _env("WATCHSTANDER_LOKI", "http://127.0.0.1:30100"))
    tempo: str = field(default_factory=lambda: _env("WATCHSTANDER_TEMPO", "http://127.0.0.1:30200"))
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=20))
    clock: Any = time.time

    def _get(self, url: str, params: dict[str, Any]) -> Any:
        r = self.http.get(url, params=params)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    # ---- Prometheus --------------------------------------------------------------------

    def prom_query(self, promql: str) -> str:
        data = self._get(f"{self.prometheus}/api/v1/query", {"query": promql})["data"]
        if data["resultType"] == "scalar":
            return f"scalar {data['result'][1]}"
        rows = data["result"]
        if not rows:
            return "no series (empty result)"
        rows.sort(key=lambda s: _num(s["value"][1]), reverse=True)
        lines = [f"{_labels(s['metric'])} {_fmt(s['value'][1])}" for s in rows[:40]]
        if len(rows) > 40:
            lines.append(f"... {len(rows) - 40} more series")
        return "\n".join(lines)

    def prom_range(self, promql: str, minutes: int = 30, step_seconds: int = 60) -> str:
        end = self.clock()
        data = self._get(
            f"{self.prometheus}/api/v1/query_range",
            {"query": promql, "start": end - minutes * 60, "end": end, "step": step_seconds},
        )["data"]
        rows = data["result"]
        if not rows:
            return "no series (empty result)"
        lines = [f"window {minutes}m step {step_seconds}s; per series: first min max last"]
        for s in rows[:30]:
            vals = [_num(v[1]) for v in s["values"]]
            lines.append(
                f"{_labels(s['metric'])} "
                + " ".join(_fmt(x) for x in (vals[0], min(vals), max(vals), vals[-1]))
                + f" ({len(vals)} points)"
            )
        if len(rows) > 30:
            lines.append(f"... {len(rows) - 30} more series")
        return "\n".join(lines)

    def prom_metrics(self, contains: str) -> str:
        names = self._get(f"{self.prometheus}/api/v1/label/__name__/values", {})["data"]
        hits = [n for n in names if contains.lower() in n.lower()]
        if not hits:
            return f"no metric names contain {contains!r}"
        return "\n".join(hits[:80]) + (f"\n... {len(hits) - 80} more" if len(hits) > 80 else "")

    def alerts(self) -> str:
        data = self._get(f"{self.prometheus}/api/v1/alerts", {})["data"]["alerts"]
        if not data:
            return "no alerts pending or firing"
        lines = []
        for a in data:
            labels = {k: v for k, v in a["labels"].items() if k not in {"severity", "prometheus"}}
            summary = a.get("annotations", {}).get("summary", "")
            lines.append(
                f"{a['state']:8} {_labels(labels)} since {a.get('activeAt', '?')} {summary}"
            )
        return "\n".join(lines)

    # ---- Loki --------------------------------------------------------------------------

    def logs(self, logql: str, minutes: int = 15, limit: int = 50) -> str:
        end = self.clock()
        data = self._get(
            f"{self.loki}/loki/api/v1/query_range",
            {
                "query": logql,
                "start": int((end - minutes * 60) * 1e9),
                "end": int(end * 1e9),
                "limit": min(limit, 200),
                "direction": "backward",
            },
        )["data"]
        lines = []
        for stream in data.get("result", []):
            who = stream["stream"].get("service_name") or _labels(stream["stream"])
            for ts, line in stream["values"]:
                hms = time.strftime("%H:%M:%S", time.gmtime(int(ts) / 1e9))
                lines.append((int(ts), f"{hms} {who} {line[:400]}"))
        if not lines:
            return "no log lines matched"
        lines.sort(reverse=True)
        return "\n".join(text for _, text in lines[:limit])

    def log_labels(self) -> str:
        labels = self._get(f"{self.loki}/loki/api/v1/labels", {}).get("data", [])
        out = [f"labels: {', '.join(labels)}"]
        if "service_name" in labels:
            vals = self._get(f"{self.loki}/loki/api/v1/label/service_name/values", {}).get(
                "data", []
            )
            out.append(f"service_name values: {', '.join(vals)}")
        return "\n".join(out)

    # ---- Tempo -------------------------------------------------------------------------

    def traces(
        self, service: str, minutes: int = 15, min_duration_ms: int = 0, errors_only: bool = False
    ) -> str:
        end = int(self.clock())
        tags = [f"service.name={service}"]
        if errors_only:
            tags.append("status=error")
        params: dict[str, Any] = {
            "tags": " ".join(tags),
            "start": end - minutes * 60,
            "end": end,
            "limit": 20,
        }
        if min_duration_ms:
            params["minDuration"] = f"{min_duration_ms}ms"
        found = self._get(f"{self.tempo}/api/search", params).get("traces", [])
        if not found:
            return "no traces matched"
        return "\n".join(
            f"{t['traceID']} {t.get('rootServiceName', '?')} {t.get('rootTraceName', '?')} "
            f"{t.get('durationMs', '?')}ms"
            for t in found
        )

    def trace(self, trace_id: str) -> str:
        # it goes into a URL path: an id only, never "../" or "?" reaching another endpoint
        if not _TRACE_ID.match(trace_id):
            raise ValueError(f"not a trace id (16 or 32 hex digits): {trace_id[:40]!r}")
        data = self._get(f"{self.tempo}/api/traces/{trace_id}", {})
        batches = (
            data.get("batches")
            or data.get("resourceSpans")
            or data.get("trace", {}).get("resourceSpans", [])
        )
        spans = []
        for b in batches:
            attrs = {a["key"]: a["value"] for a in b.get("resource", {}).get("attributes", [])}
            svc = attrs.get("service.name", {}).get("stringValue", "?")
            for scope in b.get("scopeSpans") or b.get("instrumentationLibrarySpans") or []:
                for s in scope.get("spans", []):
                    start, stop = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
                    status = s.get("status", {}).get("code", "")
                    err = " ERROR" if status in ("STATUS_CODE_ERROR", 2) else ""
                    spans.append((start, f"{svc} {s['name']} {(stop - start) / 1e6:.1f}ms{err}"))
        if not spans:
            return "trace not found or empty"
        spans.sort()
        t0 = spans[0][0]
        return "\n".join(f"+{(t - t0) / 1e6:.0f}ms {line}" for t, line in spans[:60])

    def tools(self) -> list[Tool]:
        s, i, b = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
        return [
            Tool(
                "prom_query",
                "Instant PromQL query. Returns each series with its current value, largest first.",
                {"promql": s},
                ("promql",),
                self.prom_query,
            ),
            Tool(
                "prom_range",
                "PromQL over a time window. Returns first/min/max/last per series, to see "
                "trends and when something changed.",
                {
                    "promql": s,
                    "minutes": {**i, "description": "window, default 30"},
                    "step_seconds": {**i, "description": "default 60"},
                },
                ("promql",),
                self.prom_range,
            ),
            Tool(
                "prom_metrics",
                "Find metric names containing a substring, e.g. 'hikari', 'kafka', 'http_server'.",
                {"contains": s},
                ("contains",),
                self.prom_metrics,
            ),
            Tool(
                "alerts",
                "All alerts currently pending or firing, with labels and start time.",
                {},
                (),
                self.alerts,
            ),
            Tool(
                "logs",
                "LogQL query against Loki, newest first. Example: "
                '{service_name="ledger-service"} |= "ERROR"',
                {
                    "logql": s,
                    "minutes": {**i, "description": "default 15"},
                    "limit": {**i, "description": "default 50, max 200"},
                },
                ("logql",),
                self.logs,
            ),
            Tool(
                "log_labels",
                "Label names in Loki and the service_name values, to build LogQL selectors.",
                {},
                (),
                self.log_labels,
            ),
            Tool(
                "traces",
                "Search Tempo for recent traces of a service, optionally slow ones or errors only.",
                {"service": s, "minutes": i, "min_duration_ms": i, "errors_only": b},
                ("service",),
                self.traces,
            ),
            Tool(
                "trace",
                "One trace's spans in time order with durations and error status.",
                {"trace_id": s},
                ("trace_id",),
                self.trace,
            ),
        ]


def _num(v: str) -> float:
    try:
        return float(v)
    except ValueError:
        return float("nan")


def _fmt(v: Any) -> str:
    x = _num(v) if isinstance(v, str) else float(v)
    if x != x:  # NaN
        return "NaN"
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return f"{x:.4g}"


def _labels(metric: dict[str, str]) -> str:
    name = metric.get("__name__", "")
    rest = ",".join(
        f'{k}="{v}"' for k, v in sorted(metric.items()) if k != "__name__" and k not in NOISY_LABELS
    )
    return f"{name}{{{rest}}}"
