"""Read-only tools over the observability stack: Prometheus, Loki, Tempo.

Results are summarised before the model sees them (a range query becomes first/min/max/last per
series), because raw dumps burn tokens without adding evidence.

An empty result is only a finding if the source was collecting. "No errors in the last 15
minutes" from a target that stopped being scraped, or from log streams that stopped arriving,
looks exactly like a healthy system. So an empty PromQL or LogQL result is followed by a cheap
probe of the same source, and the result says which it was: empty while the source is collecting
(a finding), or empty with the source silent (UNVERIFIED: proves nothing, and marked so in the
evidence ledger).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .base import Observation, Tool

NOISY_LABELS = {"endpoint", "instance", "prometheus", "job", "service", "container", "namespace"}


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


_TRACE_ID = re.compile(r"^(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{32})$")
_SERVICE_NAME = re.compile(r"^[a-zA-Z0-9._-]+$")
_NS_MATCHER_ANY = re.compile(r"""\bnamespace\s*(=~|!~|!=|=)\s*(?:"([^"]*)"|'([^']*)'|`([^`]*)`)""")
_SIMPLE_ALT = re.compile(r"^[a-z0-9-]+(?:\|[a-z0-9-]+)*$")
_SELECTOR_BLOCK = re.compile(r"\{([^{}]*)\}")
# Bare PromQL metric identifiers outside braces (e.g. `up` in `up{namespace="shop"} or up`).
_PROM_KEYWORDS = frozenset(
    {
        "and",
        "or",
        "unless",
        "by",
        "without",
        "on",
        "ignoring",
        "group_left",
        "group_right",
        "bool",
        "offset",
        "sum",
        "min",
        "max",
        "avg",
        "count",
        "count_values",
        "stddev",
        "stdvar",
        "topk",
        "bottomk",
        "quantile",
        "rate",
        "irate",
        "increase",
        "delta",
        "idelta",
        "deriv",
        "histogram_quantile",
        "clamp",
        "clamp_min",
        "clamp_max",
        "abs",
        "absent",
        "ceil",
        "floor",
        "round",
        "scalar",
        "vector",
        "time",
        "sort",
        "sort_desc",
        "changes",
        "resets",
        "avg_over_time",
        "min_over_time",
        "max_over_time",
        "sum_over_time",
        "count_over_time",
        "quantile_over_time",
        "last_over_time",
        "present_over_time",
        "label_replace",
        "label_join",
        "inf",
        "nan",
        "true",
        "false",
    }
)


def _strip_comments(query: str) -> str:
    """Remove `# ...` comments outside quoted strings (handles `"`, `'`, and backticks)."""
    out: list[str] = []
    i = 0
    n = len(query)
    quote: str | None = None
    while i < n:
        ch = query[i]
        if quote is not None:
            out.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < n:
                out.append(query[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#":
            while i < n and query[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_non_namespace_literals(selector: str) -> str:
    """Blank quoted non-namespace values so `pod='namespace=\"shop\"'` cannot spoof."""
    return re.sub(
        r"""(\b(?!namespace\b)[a-zA-Z_][a-zA-Z0-9_]*\s*(?:=~|!~|!=|=)\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`)""",
        r'\1""',
        selector,
    )


def _validate_selector_ns(selector: str, allowed: tuple[str, ...]) -> None:
    masked = _mask_non_namespace_literals(selector)
    matches = _NS_MATCHER_ANY.findall(masked)
    if not matches:
        raise ValueError(f"every selector must filter namespace to one of {', '.join(allowed)}")
    allowed_set = set(allowed)
    for op, dq, sq, bq in matches:
        val = dq or sq or bq
        if op in ("!=", "!~"):
            raise ValueError(f"negative namespace matcher ({op!r}) is not allowed in scoped mode")
        if op == "=":
            if val not in allowed_set:
                raise ValueError(f"namespace {val!r} is outside scope ({', '.join(allowed)})")
        elif op == "=~":
            clean = val.removeprefix("^").removesuffix("$")
            if not _SIMPLE_ALT.match(clean):
                raise ValueError(
                    f"namespace regex {val!r} must be a literal alternation of allowed namespaces"
                )
            bad = [part for part in clean.split("|") if part not in allowed_set]
            if bad:
                raise ValueError(
                    f"namespace(s) {', '.join(bad)} outside scope ({', '.join(allowed)})"
                )


def check_query_namespaces(query: str, allowed: tuple[str, ...]) -> None:
    """Defense-in-depth namespace check for PromQL/LogQL queries when enabled by scope.

    Strips comments, validates every `{...}` selector block (preventing binary-op/union bypasses,
    comment/literal spoofing, single-quote/backtick evasion, and unescaped regex dots), and rejects
    unscoped bare metric selectors. For hard multi-tenant isolation, enforce at the proxy as well.
    """
    cleaned = _strip_comments(query)
    blocks = list(_SELECTOR_BLOCK.finditer(cleaned))
    if not blocks:
        raise ValueError(
            f"query must filter namespace to one of {', '.join(allowed)} (no selector block)"
        )
    for m in blocks:
        _validate_selector_ns(m.group(1), allowed)
    # Strip selector blocks, quoted pipeline literals, and duration brackets, then reject any
    # remaining bare metric identifier (e.g. `up{namespace="shop"} or kube_pod_info`).
    remainder = _SELECTOR_BLOCK.sub("{}", cleaned)
    remainder = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`', '""', remainder)
    remainder = re.sub(r"\[[^\]]*\]", "", remainder)
    # Remove label lists inside `by (...)` / `without (...)` / `on (...)` / `ignoring (...)`
    remainder = re.sub(
        r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", remainder
    )
    for tok in re.finditer(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\b", remainder):
        word = tok.group(1)
        after = remainder[tok.end() :].lstrip()
        if after.startswith("{") or after.startswith("("):
            continue  # metric attached to a validated selector block or function call
        if word.lower() in _PROM_KEYWORDS:
            continue
        raise ValueError(f"unscoped metric/identifier {word!r} is missing a namespace selector")


#: Labels that say where a series comes from (which target or workload). An empty-result probe
#: keeps equality matchers on these, and namespace matchers, and drops the rest (status, uri,
#: le, ...), which filter what the source reports rather than say whether it reports at all.
SOURCE_LABELS = frozenset(
    {
        "namespace",
        "job",
        "service",
        "instance",
        "pod",
        "container",
        "endpoint",
        "application",
        "app",
        "service_name",
        "deployment",
        "statefulset",
        "consumergroup",
        "topic",
    }
)
#: How far back an empty-result probe looks for a source that has gone quiet.
PROBE_LOOKBACK_MINUTES = 60
#: At most this many selectors of one query are probed (each costs one or two queries).
MAX_PROBES = 3

_NAMED_SELECTOR = re.compile(r"([a-zA-Z_:][a-zA-Z0-9_:]*)?\s*\{([^{}]*)\}")
_MATCHER = re.compile(
    r"""([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`[^`]*`)"""
)


def _bare_names(cleaned: str) -> list[str]:
    """Metric names used without a selector block, e.g. `up` in `sum(up)`."""
    rest = _SELECTOR_BLOCK.sub("{}", cleaned)
    rest = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`[^`]*`', '""', rest)
    rest = re.sub(r"\[[^\]]*\]", "", rest)
    rest = re.sub(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", "", rest)
    names = []
    for tok in re.finditer(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\b", rest):
        word, after = tok.group(1), rest[tok.end() :].lstrip()
        if after.startswith(("{", "(")) or word.lower() in _PROM_KEYWORDS:
            continue
        names.append(word)
    return names


def source_selectors(promql: str) -> list[str]:
    """The series selectors behind a PromQL expression, cut down to the labels that name a
    source: what to probe when the expression comes back empty."""
    cleaned = _strip_comments(promql)
    out: list[str] = []
    for m in _NAMED_SELECTOR.finditer(cleaned):
        name = m.group(1) if m.group(1) and m.group(1).lower() not in _PROM_KEYWORDS else ""
        kept = [
            f"{label}{op}{value}"
            for label, op, value in _MATCHER.findall(m.group(2))
            if label == "namespace"
            or (op == "=" and (label in SOURCE_LABELS or label == "__name__"))
        ]
        if not name and not any(k.startswith("__name__=") for k in kept):
            continue
        sel = f"{name}{{{','.join(kept)}}}" if kept else name
        if sel not in out:
            out.append(sel)
    for name in _bare_names(cleaned):
        if name not in out:
            out.append(name)
    return out


def stream_selector(logql: str) -> str | None:
    """The stream selector of a LogQL query: its first `{...}`, quotes respected."""
    start = logql.find("{")
    if start < 0:
        return None
    quote: str | None = None
    i = start + 1
    while i < len(logql):
        ch = logql[i]
        if quote is not None:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ('"', "'", "`"):
            quote = ch
        elif ch == "}":
            return logql[start : i + 1]
        i += 1
    return None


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
    #: When set, prom_query, prom_range and logs require queries scoped to these namespaces.
    allowed_namespaces: tuple[str, ...] | None = None

    def _get(self, url: str, params: dict[str, Any]) -> Any:
        r = self.http.get(url, params=params)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    # ---- Prometheus --------------------------------------------------------------------

    def prom_query(self, promql: str) -> str:
        if self.allowed_namespaces is not None:
            check_query_namespaces(promql, self.allowed_namespaces)
        data = self._get(f"{self.prometheus}/api/v1/query", {"query": promql})["data"]
        if data["resultType"] == "scalar":
            return f"scalar {data['result'][1]}"
        rows = data["result"]
        if not rows:
            return self._empty_prom(promql)
        rows.sort(key=lambda s: _num(s["value"][1]), reverse=True)
        lines = [f"{_labels(s['metric'])} {_fmt(s['value'][1])}" for s in rows[:40]]
        if len(rows) > 40:
            lines.append(f"... {len(rows) - 40} more series")
        return "\n".join(lines)

    def prom_range(self, promql: str, minutes: int = 30, step_seconds: int = 60) -> str:
        if self.allowed_namespaces is not None:
            check_query_namespaces(promql, self.allowed_namespaces)
        end = self.clock()
        data = self._get(
            f"{self.prometheus}/api/v1/query_range",
            {"query": promql, "start": end - minutes * 60, "end": end, "step": step_seconds},
        )["data"]
        rows = data["result"]
        if not rows:
            return self._empty_prom(promql, minutes)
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

    def _empty_prom(self, promql: str, minutes: int = 0) -> Observation:
        """An empty PromQL result, with whether its sources are being scraped right now."""
        head = "no series (empty result)"
        sels = source_selectors(promql)[:MAX_PROBES]
        if not sels:
            return Observation(
                f"{head}\nUNVERIFIED: the query names no series to check collection against, so "
                "this empty result proves nothing",
                unverified=True,
            )
        lookback = max(minutes, PROBE_LOOKBACK_MINUTES)
        live, silent = [], []
        for sel in sels:
            try:
                now = self._prom_count(f"count({sel})")
                if now:
                    live.append(f"{sel}: {now} series now")
                    continue
                before = self._prom_count(f"count(last_over_time({sel}[{lookback}m]))")
            except Exception as e:  # the probe failing is no evidence either way
                silent.append(f"{sel}: could not check ({type(e).__name__}: {str(e)[:120]})")
                continue
            if before:
                silent.append(
                    f"{sel} has no series now but had {before} in the last {lookback}m: its "
                    "target is down or no longer scraped"
                )
            else:
                silent.append(
                    f"{sel} has had no series in the last {lookback}m: it is not collected under "
                    "this name and these labels (prom_metrics finds names)"
                )
        if silent:
            return Observation(
                f"{head}\nUNVERIFIED: " + "; ".join(silent) + ". An empty result from a source "
                "that is not collecting looks like a healthy one, so this proves nothing.",
                unverified=True,
            )
        return Observation(
            f"{head}\ncoverage: the sources are being scraped ({'; '.join(live)}), so the empty "
            "result is a finding."
        )

    def _prom_count(self, promql: str) -> int:
        if self.allowed_namespaces is not None:
            check_query_namespaces(promql, self.allowed_namespaces)
        data = self._get(f"{self.prometheus}/api/v1/query", {"query": promql})["data"]
        rows = data.get("result") or []
        if data.get("resultType") == "scalar":
            return _total([{"value": rows}]) if rows else 0
        return _total(rows)

    def _empty_logs(self, logql: str, minutes: int, end: float) -> Observation:
        """No log lines matched: did the selected streams ingest anything at all?"""
        head = "no log lines matched"
        sel = stream_selector(logql)
        if sel is None:
            return Observation(
                f"{head}\nUNVERIFIED: no stream selector to check ingestion against, so this "
                "proves nothing",
                unverified=True,
            )
        try:
            n = self._loki_count(sel, minutes, end)
            if n:
                return Observation(
                    f"{head}\ncoverage: the streams {sel} ingested {n} lines in the last "
                    f"{minutes}m and none matched, so the empty result is a finding."
                )
            lookback = max(minutes, PROBE_LOOKBACK_MINUTES)
            earlier = self._loki_count(sel, lookback, end) if lookback > minutes else 0
        except Exception as e:
            return Observation(
                f"{head}\nUNVERIFIED: could not check whether {sel} is ingesting "
                f"({type(e).__name__}: {str(e)[:120]}), so this proves nothing",
                unverified=True,
            )
        if earlier:
            why = (
                f"the streams {sel} ingested no lines in the last {minutes}m but {earlier} in the "
                f"last {lookback}m: their logs have stopped arriving, or the service went quiet"
            )
        else:
            why = (
                f"the streams {sel} ingested no lines in the last {lookback}m: nothing matches "
                "that selector, or nothing is shipping its logs (log_labels lists the streams)"
            )
        return Observation(
            f"{head}\nUNVERIFIED: {why}. A quiet source and a broken pipeline look the same, so "
            "this proves nothing.",
            unverified=True,
        )

    def _loki_count(self, selector: str, minutes: int, end: float) -> int:
        query = f"sum(count_over_time({selector}[{minutes}m]))"
        if self.allowed_namespaces is not None:
            check_query_namespaces(query, self.allowed_namespaces)
        data = self._get(f"{self.loki}/loki/api/v1/query", {"query": query, "time": int(end * 1e9)})
        rows = (data.get("data") or {}).get("result") or []
        return _total(rows)

    def prom_metrics(self, contains: str) -> str:
        names = self._get(f"{self.prometheus}/api/v1/label/__name__/values", {})["data"]
        hits = [n for n in names if contains.lower() in n.lower()]
        if not hits:
            return f"no metric names contain {contains!r}"
        return "\n".join(hits[:80]) + (f"\n... {len(hits) - 80} more" if len(hits) > 80 else "")

    def alerts(self) -> str:
        data = self._get(f"{self.prometheus}/api/v1/alerts", {})["data"]["alerts"]
        if self.allowed_namespaces is not None:
            allowed = set(self.allowed_namespaces)
            data = [a for a in data if a.get("labels", {}).get("namespace") in allowed]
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
        if self.allowed_namespaces is not None:
            check_query_namespaces(logql, self.allowed_namespaces)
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
            return self._empty_logs(logql, minutes, end)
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
        if not _SERVICE_NAME.match(service):
            raise ValueError(f"invalid service name: {service!r}")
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


def _total(rows: list[dict[str, Any]]) -> int:
    """The sum of an instant vector's values, NaN ignored (a count probe's answer)."""
    vals = [_num(r["value"][1]) for r in rows]
    return int(sum(v for v in vals if v == v))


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
