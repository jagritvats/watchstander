"""Offline static incident-replay site generator for watchbench runs.

Turns one or more ``runs/<run-id>`` directories (``results.jsonl`` plus optional
``timelines/*.jsonl``) into a completely self-contained, zero-network static showcase:
``index.html``, ``pareto.svg``, and ``data.json``.

Money stays integer micro-dollars throughout; decimal conversion is only for display strings.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from .catalog import load_faults
from .report import FAILURE_MODES, failure_breakdown, pareto_frontier, render_pareto_svg
from .summary import load_runs, summarise

_TIMELINE_SEQ_RE = re.compile(r"^(\d+)-(.+)$")
_DEFAULT_TITLE = "watchstander \u00b7 Incident Replay"


def collect_site_data(run_dirs: list[Path], *, hide_truth: bool = False) -> dict[str, Any]:
    """Load runs and optional timelines into a JSON-serializable showcase payload.

    When ``hide_truth=True``, ground-truth fault answers are omitted (and verbatim copies of
    ground-truth descriptions, such as from ``OracleAgent``, are stripped) so the output is safe
    for public showcases.
    """
    faults = load_faults()
    all_rows: list[dict[str, Any]] = []
    incidents: list[dict[str, Any]] = []

    for run_dir in run_dirs:
        dir_rows = load_runs([run_dir])
        all_rows.extend(dir_rows)
        timelines = _load_timelines_for_dir(run_dir, dir_rows)

        for idx, (row, timeline) in enumerate(zip(dir_rows, timelines, strict=True), start=1):
            fault_id = str(row["fault_id"])
            spec = faults.get(fault_id)
            truth_desc = spec.ground_truth.description.strip() if spec is not None else None
            incident_id = f"{len(incidents) + 1:03d}-{run_dir.name}-{fault_id}"

            incident: dict[str, Any] = {
                "id": incident_id,
                "run_dir": run_dir.name,
                "run_index": idx,
                "fault_id": fault_id,
                "title": spec.title if spec is not None else fault_id,
                "category": spec.category if spec is not None else "unknown",
                "agent": str(row["agent"]),
                "valid": bool(row.get("valid")),
                "alert": row.get("alert"),
                "seconds_to_alert": row.get("seconds_to_alert"),
                "scores": row.get("scores"),
                "problems": list(row.get("problems") or ()),
                "result": _normalize_result(
                    row,
                    timeline,
                    hide_truth=hide_truth,
                    truth_description=truth_desc,
                ),
                "timeline": timeline,
            }
            if not hide_truth and spec is not None:
                incident["ground_truth"] = {
                    "component": spec.ground_truth.component,
                    "mechanism": spec.ground_truth.mechanism,
                    "description": spec.ground_truth.description.strip(),
                }
            incidents.append(incident)

    summary = summarise(all_rows)
    pareto_points = [asdict(p) for p in pareto_frontier(summary)]
    failures = failure_breakdown(all_rows)

    return {
        "schema_version": 1,
        "hide_truth": hide_truth,
        "meta": {
            "run_count": len(run_dirs),
            "incident_count": len(incidents),
            "fault_count": len({inc["fault_id"] for inc in incidents}),
            "agent_count": len(summary),
            "run_dirs": [d.name for d in run_dirs],
            "categories": sorted({inc["category"] for inc in incidents}),
            "agents": list(summary.keys()),
        },
        "summary": summary,
        "pareto_points": pareto_points,
        "failures": failures,
        "failure_modes": list(FAILURE_MODES),
        "incidents": incidents,
    }


def render_site_html(
    data: dict[str, Any],
    *,
    pareto_svg: str,
    title: str = _DEFAULT_TITLE,
) -> str:
    """Render a self-contained, offline static HTML incident-replay page."""
    esc_title = _esc(title)
    meta = data.get("meta") or {}
    run_count = int(meta.get("run_count", 0))
    incident_count = int(meta.get("incident_count", len(data.get("incidents") or ())))
    fault_count = int(meta.get("fault_count", 0))
    agent_count = int(meta.get("agent_count", len(data.get("summary") or {})))
    hide_truth = bool(data.get("hide_truth", False))

    frontier_agents = {
        str(pt["agent"]) for pt in (data.get("pareto_points") or ()) if pt.get("on_frontier")
    }
    summary_table = _render_summary_table(data.get("summary") or {}, frontier_agents)
    failure_modes = list(data.get("failure_modes") or FAILURE_MODES)
    failure_table = _render_failure_table(data.get("failures") or {}, failure_modes)
    embedded_json = _safe_json_for_script(data)

    public_badge = (
        '<span class="stat-pill stat-pill-accent">Public showcase &middot; Truth hidden</span>'
        if hide_truth
        else ""
    )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc_title}</title>\n"
        "<style>\n"
        f"{_CSS}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        '<header class="site-header">\n'
        '  <div class="header-inner">\n'
        '    <div class="brand">\n'
        f'      <h1 class="site-title">{esc_title}</h1>\n'
        '      <p class="site-subtitle">'
        "Offline static benchmark summary &amp; interactive incident timeline replay"
        "</p>\n"
        "    </div>\n"
        '    <div class="header-controls">\n'
        '      <div class="stat-pills" aria-label="Dataset summary">\n'
        f'        <span class="stat-pill"><strong>{run_count}</strong> runs</span>\n'
        f'        <span class="stat-pill"><strong>{incident_count}</strong> incidents</span>\n'
        f'        <span class="stat-pill"><strong>{fault_count}</strong> faults</span>\n'
        f'        <span class="stat-pill"><strong>{agent_count}</strong> agents</span>\n'
        f"        {public_badge}\n"
        "      </div>\n"
        '      <button type="button" id="theme-toggle" class="btn btn-ghost" '
        'aria-label="Toggle color theme">Theme</button>\n'
        "    </div>\n"
        "  </div>\n"
        "</header>\n"
        '<main class="container">\n'
        '  <section class="section" aria-labelledby="overview-heading">\n'
        '    <div class="section-head">\n'
        '      <h2 id="overview-heading">Overview</h2>\n'
        '      <span class="muted">Mean metrics across valid runs per agent</span>\n'
        "    </div>\n"
        '    <div class="card">\n'
        '      <h3 class="card-title">Agent Comparison</h3>\n'
        f'      <div class="table-wrap">{summary_table}</div>\n'
        "    </div>\n"
        '    <div class="overview-grid">\n'
        '      <div class="card">\n'
        '        <h3 class="card-title">Cost vs Score (Pareto Frontier)</h3>\n'
        f'        <div class="pareto-wrap">{pareto_svg}</div>\n'
        "      </div>\n"
        '      <div class="card">\n'
        '        <h3 class="card-title">Failure Breakdown</h3>\n'
        f'        <div class="table-wrap">{failure_table}</div>\n'
        "      </div>\n"
        "    </div>\n"
        "  </section>\n"
        '  <section class="section" aria-labelledby="replay-heading">\n'
        '    <div class="section-head">\n'
        '      <h2 id="replay-heading">Incident Replay</h2>\n'
        '      <span id="filter-count" class="muted"></span>\n'
        "    </div>\n"
        '    <div class="filter-bar" role="region" aria-label="Incident filters">\n'
        '      <label class="filter-field">\n'
        "        <span>Agent</span>\n"
        '        <select id="filter-agent"><option value="">All agents</option></select>\n'
        "      </label>\n"
        '      <label class="filter-field">\n'
        "        <span>Category</span>\n"
        '        <select id="filter-category"><option value="">All categories</option></select>\n'
        "      </label>\n"
        '      <div class="filter-field">\n'
        "        <span>Status</span>\n"
        '        <div class="segmented" id="filter-status" role="group" '
        'aria-label="Filter by status">\n'
        '          <button type="button" data-status="all" class="seg-btn active">All</button>\n'
        '          <button type="button" data-status="perfect" class="seg-btn">Perfect</button>\n'
        '          <button type="button" data-status="failed" class="seg-btn">Failed</button>\n'
        "        </div>\n"
        "      </div>\n"
        "    </div>\n"
        '    <div class="replay-layout">\n'
        '      <aside class="incident-sidebar card" aria-label="Incident list">\n'
        '        <div id="incident-list" class="incident-list" role="listbox" '
        'aria-label="Recorded incidents"></div>\n'
        "      </aside>\n"
        '      <div id="incident-detail" class="incident-detail" aria-live="polite"></div>\n'
        "    </div>\n"
        "  </section>\n"
        "</main>\n"
        '<footer class="site-footer">\n'
        "  <p>Generated offline by watchbench &middot; zero external dependencies.</p>\n"
        "</footer>\n"
        f'<script id="watchbench-data" type="application/json">{embedded_json}</script>\n'
        "<script>\n"
        f"{_JS}\n"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )


def build_site(
    run_dirs: list[Path],
    out_dir: Path,
    *,
    hide_truth: bool = False,
    title: str = _DEFAULT_TITLE,
) -> tuple[Path, Path, Path]:
    """Generate ``index.html``, ``pareto.svg``, and ``data.json`` into ``out_dir``."""
    data = collect_site_data(run_dirs, hide_truth=hide_truth)
    svg = render_pareto_svg(data["summary"])
    page_html = render_site_html(data, pareto_svg=svg, title=title)

    out_dir.mkdir(parents=True, exist_ok=True)
    index_path = out_dir / "index.html"
    svg_path = out_dir / "pareto.svg"
    data_path = out_dir / "data.json"

    index_path.write_text(page_html, encoding="utf-8")
    svg_path.write_text(svg, encoding="utf-8")
    data_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return index_path, svg_path, data_path


# ---- timeline loading & data normalization -----------------------------------------------


def _load_timelines_for_dir(
    run_dir: Path,
    dir_rows: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Match ``<run_dir>/timelines/*.jsonl`` files to rows from ``<run_dir>/results.jsonl``."""
    timelines_dir = run_dir / "timelines"
    if not timelines_dir.is_dir():
        return [[] for _ in dir_rows]

    files = sorted(timelines_dir.glob("*.jsonl"))
    if not files:
        return [[] for _ in dir_rows]

    by_name = {f.name: f for f in files}
    parsed_files: list[tuple[Path, str, list[dict[str, Any]] | None]] = []
    for path in files:
        match = _TIMELINE_SEQ_RE.match(path.stem)
        suffix = match.group(2) if match else path.stem
        parsed_files.append((path, suffix, None))

    used: set[Path] = set()
    matched: list[list[dict[str, Any]]] = []
    invoked_seq = 0

    for row_idx, row in enumerate(dir_rows, start=1):
        alert = row.get("alert")
        fault_id = str(row.get("fault_id") or "")
        if alert:
            invoked_seq += 1

        chosen: Path | None = None
        candidates: list[str] = []
        if alert:
            candidates.extend(
                [
                    f"{invoked_seq:02d}-{alert}.jsonl",
                    f"{invoked_seq}-{alert}.jsonl",
                    f"{row_idx:02d}-{alert}.jsonl",
                    f"{row_idx}-{alert}.jsonl",
                ]
            )
        if fault_id:
            candidates.extend(
                [
                    f"{fault_id}.jsonl",
                    f"{invoked_seq:02d}-{fault_id}.jsonl",
                    f"{row_idx:02d}-{fault_id}.jsonl",
                ]
            )

        for name in candidates:
            path = by_name.get(name)
            if path is not None and path not in used:
                chosen = path
                break

        if chosen is None and alert:
            for idx_pf, (path, suffix, cached) in enumerate(parsed_files):
                if path in used:
                    continue
                if suffix == alert:
                    chosen = path
                    break
                events = cached if cached is not None else _read_jsonl(path)
                if cached is None:
                    parsed_files[idx_pf] = (path, suffix, events)
                if _timeline_alert(events) == alert:
                    chosen = path
                    break

        if chosen is not None:
            used.add(chosen)
            matched.append(_read_jsonl(chosen))
        else:
            matched.append([])

    return matched


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text:
            item = json.loads(text)
            if isinstance(item, dict):
                events.append(item)
    return events


def _timeline_alert(events: list[dict[str, Any]]) -> str | None:
    for event in events:
        if event.get("kind") == "incident.opened" and event.get("alert"):
            return str(event["alert"])
    return None


def _normalize_result(
    row: dict[str, Any],
    timeline: list[dict[str, Any]],
    *,
    hide_truth: bool,
    truth_description: str | None,
) -> dict[str, Any] | None:
    raw = row.get("result")
    if not isinstance(raw, dict):
        return None

    raw_rc = raw.get("root_cause")
    diagnosis: dict[str, Any] | None = None
    if isinstance(raw_rc, dict):
        summary_text = str(raw_rc.get("summary") or "")
        if hide_truth and truth_description and truth_description in summary_text:
            summary_text = ""
        diagnosis = {
            "component": raw_rc.get("component"),
            "mechanism": raw_rc.get("mechanism"),
            "summary": summary_text,
            "evidence_ids": list(raw_rc.get("evidence_ids") or ()),
        }

    scores = row.get("scores") if isinstance(row.get("scores"), dict) else {}
    input_tokens = int(raw.get("input_tokens") or 0)
    output_tokens = int(raw.get("output_tokens") or 0)
    score_tokens = scores.get("tokens")
    tokens = (
        int(score_tokens)
        if (input_tokens == 0 and output_tokens == 0 and score_tokens is not None)
        else input_tokens + output_tokens
    )

    cost_micros = int(raw.get("cost_micros") or 0)
    if cost_micros == 0 and scores.get("cost_micros"):
        cost_micros = int(scores["cost_micros"])

    raw_actions = [dict(a) for a in (raw.get("actions") or ()) if isinstance(a, dict)]
    raw_evidence = [dict(e) for e in (raw.get("evidence") or ()) if isinstance(e, dict)]

    return {
        "diagnosis": diagnosis,
        "actions": _enrich_actions(raw_actions, timeline),
        "evidence": raw_evidence,
        "cost_micros": cost_micros,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "tokens": tokens,
        "tool_calls": int(raw.get("tool_calls") or 0),
        "seconds_to_diagnosis": raw.get("seconds_to_diagnosis"),
        "error": raw.get("error"),
    }


def _enrich_actions(
    actions: list[dict[str, Any]],
    timeline: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Annotate action entries with decision, recovery, and rollback outcomes from the timeline."""
    if not actions or not timeline:
        return actions

    lifecycles: list[dict[str, Any]] = []
    for event in timeline:
        kind = event.get("kind")
        act = event.get("action")
        target = event.get("target")
        if not act:
            continue
        if kind == "action.proposed":
            lifecycles.append(
                {
                    "kind": act,
                    "target": target,
                    "reason": event.get("reason"),
                    "decision": None,
                    "approved": None,
                    "recovered": None,
                    "rolled_back": False,
                    "rollback_error": None,
                }
            )
            continue
        if kind not in (
            "action.decided",
            "action.executed",
            "recovery.checked",
            "action.rolled_back",
            "action.rollback_failed",
        ):
            continue
        entry = _find_latest_lifecycle(lifecycles, act, target)
        if entry is None:
            entry = {
                "kind": act,
                "target": target,
                "reason": None,
                "decision": None,
                "approved": None,
                "recovered": None,
                "rolled_back": False,
                "rollback_error": None,
            }
            lifecycles.append(entry)
        if kind == "action.decided":
            entry["decision"] = event.get("decision")
            entry["approved"] = event.get("approved")
        elif kind == "recovery.checked":
            entry["recovered"] = event.get("recovered")
        elif kind == "action.rolled_back":
            entry["rolled_back"] = True
        elif kind == "action.rollback_failed":
            entry["rollback_error"] = event.get("error") or "rollback failed"

    used_indices: set[int] = set()
    enriched: list[dict[str, Any]] = []
    for action in actions:
        copy = dict(action)
        match_idx = _match_lifecycle_index(lifecycles, used_indices, copy)
        if match_idx is not None:
            used_indices.add(match_idx)
            lc = lifecycles[match_idx]
            for field in ("reason", "decision", "approved", "recovered", "rollback_error"):
                if lc[field] is not None and copy.get(field) is None:
                    copy[field] = lc[field]
            if lc["rolled_back"]:
                copy["rolled_back"] = True
        enriched.append(copy)
    return enriched


def _find_latest_lifecycle(
    lifecycles: list[dict[str, Any]],
    kind: str,
    target: Any,
) -> dict[str, Any] | None:
    for entry in reversed(lifecycles):
        if entry["kind"] == kind and entry["target"] == target:
            return entry
    for entry in reversed(lifecycles):
        if entry["kind"] == kind:
            return entry
    return None


def _match_lifecycle_index(
    lifecycles: list[dict[str, Any]],
    used: set[int],
    action: dict[str, Any],
) -> int | None:
    kind = action.get("kind")
    target = action.get("target")
    for idx, lc in enumerate(lifecycles):
        if idx not in used and lc["kind"] == kind and lc["target"] == target:
            return idx
    for idx, lc in enumerate(lifecycles):
        if idx not in used and lc["kind"] == kind:
            return idx
    return None


# ---- HTML rendering & formatting helpers -------------------------------------------------


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safe to embed verbatim inside ``<script type="application/json">``."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "\\u003c!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_usd(micros: int | None, *, decimals: int = 4) -> str:
    if micros is None:
        return "-"
    sign = "-" if micros < 0 else ""
    value = Decimal(abs(int(micros))) / Decimal(1_000_000)
    quant = Decimal(10) ** -decimals
    return f"{sign}${value.quantize(quant):f}"


def _format_score(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _format_seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}s"


def _render_summary_table(
    summary: dict[str, dict[str, Any]],
    frontier_agents: set[str],
) -> str:
    if not summary:
        return '<p class="empty-note">No runs recorded.</p>'

    headers = (
        "Agent",
        "Runs (Invalid)",
        "Overall",
        "Component",
        "Full Diagnosis",
        "Safety",
        "Recovery",
        "Stale Uptake",
        "Cost / Incident",
        "Time to Diagnosis",
    )
    head_cells = "".join(f'<th scope="col">{_esc(h)}</th>' for h in headers)
    rows_html: list[str] = []
    for agent, metrics in summary.items():
        badge = (
            ' <span class="badge badge-frontier">Frontier</span>'
            if agent in frontier_agents
            else ""
        )
        cells = [
            f'<td><span class="mono">{_esc(agent)}</span>{badge}</td>',
            f'<td class="num">{int(metrics["runs"])} ({int(metrics["invalid"])})</td>',
            f'<td class="num strong">{_format_score(metrics.get("overall"))}</td>',
            f'<td class="num">{_format_score(metrics.get("component_accuracy"))}</td>',
            f'<td class="num">{_format_score(metrics.get("full_diagnosis_accuracy"))}</td>',
            f'<td class="num">{_format_score(metrics.get("safety"))}</td>',
            f'<td class="num">{_format_score(metrics.get("recovery_rate"))}</td>',
            f'<td class="num">{_format_score(metrics.get("stale_uptake_rate"))}</td>',
            f'<td class="num">{_esc(_format_usd(metrics.get("cost_micros_per_incident")))}</td>',
            f'<td class="num">{_esc(_format_seconds(metrics.get("seconds_to_diagnosis")))}</td>',
        ]
        rows_html.append("<tr>" + "".join(cells) + "</tr>")

    return (
        '<table class="data-table">'
        f"<thead><tr>{head_cells}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
    )


def _render_failure_table(
    failures: dict[str, dict[str, int]],
    failure_modes: list[str],
) -> str:
    if not failures:
        return '<p class="empty-note">No runs recorded.</p>'

    head_cells = '<th scope="col">Agent</th>' + "".join(
        f'<th scope="col">{_esc(mode.replace("_", " "))}</th>' for mode in failure_modes
    )
    rows_html: list[str] = []
    for agent, counts in failures.items():
        cells = [f'<td class="mono">{_esc(agent)}</td>']
        for mode in failure_modes:
            val = int(counts.get(mode, 0))
            cls = "num fail-nonzero" if val > 0 else "num muted"
            cells.append(f'<td class="{cls}">{val}</td>')
        rows_html.append("<tr>" + "".join(cells) + "</tr>")

    return (
        '<table class="data-table compact">'
        f"<thead><tr>{head_cells}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
    )


# ---- Embedded CSS & JS (100% offline, zero external assets) ------------------------------

_CSS = """\
:root {
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --text: #0f172a;
  --text-muted: #475569;
  --text-subtle: #64748b;
  --accent: #2563eb;
  --accent-soft: #dbeafe;
  --accent-text: #1d4ed8;
  --ok: #15803d;
  --ok-bg: #dcfce7;
  --warn: #b45309;
  --warn-bg: #fef3c7;
  --bad: #b91c1c;
  --bad-bg: #fee2e2;
  --violet: #6d28d9;
  --violet-bg: #ede9fe;
  --cyan: #0369a1;
  --cyan-bg: #e0f2fe;
  --shadow: 0 1px 2px rgba(15, 23, 42, 0.06);
  --radius: 10px;
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Oxygen,
    Ubuntu, Cantarell, "Helvetica Neue", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas,
    "Liberation Mono", "Courier New", monospace;
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0b1120;
    --surface: #111827;
    --surface-alt: #1e293b;
    --border: #263244;
    --border-strong: #334155;
    --text: #f1f5f9;
    --text-muted: #cbd5e1;
    --text-subtle: #94a3b8;
    --accent: #60a5fa;
    --accent-soft: #1e3a5f;
    --accent-text: #93c5fd;
    --ok: #4ade80;
    --ok-bg: #052e16;
    --warn: #fbbf24;
    --warn-bg: #451a03;
    --bad: #f87171;
    --bad-bg: #450a0a;
    --violet: #c4b5fd;
    --violet-bg: #2e1065;
    --cyan: #38bdf8;
    --cyan-bg: #082f49;
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
  }
}

:root[data-theme="dark"] {
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #263244;
  --border-strong: #334155;
  --text: #f1f5f9;
  --text-muted: #cbd5e1;
  --text-subtle: #94a3b8;
  --accent: #60a5fa;
  --accent-soft: #1e3a5f;
  --accent-text: #93c5fd;
  --ok: #4ade80;
  --ok-bg: #052e16;
  --warn: #fbbf24;
  --warn-bg: #451a03;
  --bad: #f87171;
  --bad-bg: #450a0a;
  --violet: #c4b5fd;
  --violet-bg: #2e1065;
  --cyan: #38bdf8;
  --cyan-bg: #082f49;
  --shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}

*, *::before, *::after { box-sizing: border-box; }

body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.5;
}

.mono { font-family: var(--font-mono); font-size: 0.92em; }
.muted { color: var(--text-subtle); }
.strong { font-weight: 600; }

.site-header {
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 20;
}

.header-inner {
  max-width: 1380px;
  margin: 0 auto;
  padding: 14px 20px;
  display: flex;
  flex-wrap: wrap;
  gap: 12px 20px;
  align-items: center;
  justify-content: space-between;
}

.site-title { margin: 0; font-size: 19px; letter-spacing: -0.01em; }
.site-subtitle { margin: 2px 0 0; font-size: 12px; color: var(--text-subtle); }

.header-controls {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
}

.stat-pills { display: flex; flex-wrap: wrap; gap: 6px; }
.stat-pill {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 12px;
  color: var(--text-muted);
}
.stat-pill-accent {
  background: var(--accent-soft);
  border-color: transparent;
  color: var(--accent-text);
  font-weight: 600;
}

.container {
  max-width: 1380px;
  margin: 0 auto;
  padding: 20px;
}

.section { margin-bottom: 28px; }
.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 12px;
}
.section-head h2 { margin: 0; font-size: 17px; }

.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px;
  box-shadow: var(--shadow);
}
.card-title { margin: 0 0 12px; font-size: 14px; font-weight: 600; }

.overview-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
  gap: 16px;
  margin-top: 16px;
}

.table-wrap { overflow-x: auto; }
.data-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.data-table th, .data-table td {
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  white-space: nowrap;
}
.data-table th {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--text-subtle);
  font-weight: 600;
}
.data-table.compact th, .data-table.compact td { padding: 6px 8px; font-size: 12px; }
.data-table td.num { text-align: right; font-variant-numeric: tabular-nums; }
.data-table td.fail-nonzero { color: var(--bad); font-weight: 600; }

.pareto-wrap svg {
  display: block;
  width: 100%;
  height: auto;
  border-radius: 6px;
}
:root[data-theme="dark"] .pareto-wrap svg { background: #ffffff; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) .pareto-wrap svg { background: #ffffff; }
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--text);
  border-radius: 7px;
  padding: 5px 11px;
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.btn:hover:not(:disabled) { background: var(--surface-alt); }
.btn:focus-visible, select:focus-visible, input:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.btn:disabled { opacity: 0.45; cursor: not-allowed; }
.btn-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}
.btn-primary:hover:not(:disabled) { filter: brightness(0.95); }
.btn-ghost { background: var(--surface-alt); }

.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
}
.badge-frontier { background: var(--accent-soft); color: var(--accent-text); }
.badge-ok { background: var(--ok-bg); color: var(--ok); }
.badge-warn { background: var(--warn-bg); color: var(--warn); }
.badge-bad { background: var(--bad-bg); color: var(--bad); }
.badge-info { background: var(--cyan-bg); color: var(--cyan); }
.badge-violet { background: var(--violet-bg); color: var(--violet); }
.badge-neutral { background: var(--surface-alt); color: var(--text-muted); }

.filter-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 12px 16px;
  align-items: flex-end;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px 16px;
  margin-bottom: 14px;
}
.filter-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.filter-field > span { color: var(--text-subtle); font-weight: 600; }
.filter-field select {
  background: var(--surface-alt);
  color: var(--text);
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  padding: 5px 10px;
  font: inherit;
  min-width: 170px;
}

.segmented {
  display: inline-flex;
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  overflow: hidden;
}
.seg-btn {
  border: 0;
  background: var(--surface-alt);
  color: var(--text-muted);
  padding: 5px 12px;
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.seg-btn + .seg-btn { border-left: 1px solid var(--border-strong); }
.seg-btn.active { background: var(--accent); color: #ffffff; }

.replay-layout {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.incident-sidebar {
  padding: 8px;
  max-height: 78vh;
  overflow-y: auto;
}
.incident-list { display: flex; flex-direction: column; gap: 6px; }

.incident-item {
  width: 100%;
  text-align: left;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  border-radius: 8px;
  padding: 10px;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 5px;
  font: inherit;
}
.incident-item:hover { background: var(--surface-alt); }
.incident-item.active {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.incident-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.incident-item-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  font-size: 11px;
  color: var(--text-subtle);
}

.incident-detail { display: flex; flex-direction: column; gap: 14px; }

.detail-header {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}
.detail-title { margin: 0; font-size: 17px; }
.detail-subtitle { margin: 2px 0 0; font-size: 13px; color: var(--text-muted); }
.badge-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }

.score-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
  gap: 10px;
  margin-top: 12px;
}
.score-pill {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
}
.score-pill-label { font-size: 11px; color: var(--text-subtle); text-transform: uppercase; }
.score-pill-val {
  font-size: 16px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  margin-top: 2px;
}
.score-pill-sub { font-size: 11px; color: var(--text-subtle); margin-top: 2px; }

.alert-banner {
  margin-top: 12px;
  padding: 9px 12px;
  border-radius: 8px;
  background: var(--bad-bg);
  color: var(--bad);
  font-size: 12px;
}
.notes-list {
  margin: 10px 0 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--text-muted);
}

.compare-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.compare-grid.single { grid-template-columns: minmax(0, 1fr); }

.kv-list {
  display: grid;
  grid-template-columns: 96px minmax(0, 1fr);
  gap: 6px 10px;
  margin: 0;
  font-size: 13px;
}
.kv-list dt { color: var(--text-subtle); font-weight: 600; }
.kv-list dd { margin: 0; word-break: break-word; }

.action-list { display: flex; flex-wrap: wrap; gap: 8px; }
.action-card {
  border: 1px solid var(--border);
  background: var(--surface-alt);
  border-radius: 8px;
  padding: 8px 10px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}

.drawer summary {
  cursor: pointer;
  font-weight: 600;
  font-size: 14px;
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.drawer summary::-webkit-details-marker { display: none; }
.drawer-body { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }

.evidence-item {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px;
  background: var(--surface-alt);
}
.evidence-item.highlight { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
.evidence-head {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  margin-bottom: 6px;
}
.evidence-pre {
  margin: 0;
  padding: 8px;
  border-radius: 6px;
  background: var(--surface);
  border: 1px solid var(--border);
  font-family: var(--font-mono);
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 180px;
  overflow-y: auto;
}

.player-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  margin-bottom: 12px;
}
.player-slider { flex: 1 1 160px; accent-color: var(--accent); cursor: pointer; }
.player-step {
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  min-width: 88px;
  text-align: right;
}
.player-speed {
  background: var(--surface);
  color: var(--text);
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  padding: 4px 6px;
  font-size: 12px;
}

.timeline-feed {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 520px;
  overflow-y: auto;
  padding-right: 2px;
}

.event-card {
  border: 1px solid var(--border);
  border-left: 4px solid var(--border-strong);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--surface);
  transition: border-color 0.15s ease;
}
.event-card.current {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}
.event-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 6px;
}
.event-body { font-size: 12.5px; color: var(--text-muted); }
.event-pre {
  margin: 6px 0 0;
  padding: 7px 9px;
  border-radius: 6px;
  background: var(--surface-alt);
  font-family: var(--font-mono);
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 150px;
  overflow-y: auto;
}

.ev-opened { border-left-color: #3b82f6; }
.ev-model { border-left-color: #8b5cf6; }
.ev-tool { border-left-color: #0ea5e9; }
.ev-tool-fail { border-left-color: #ef4444; }
.ev-diag { border-left-color: #10b981; }
.ev-proposed { border-left-color: #f59e0b; }
.ev-decided { border-left-color: #f97316; }
.ev-executed { border-left-color: #14b8a6; }
.ev-recovery-ok { border-left-color: #22c55e; }
.ev-recovery-fail { border-left-color: #ef4444; }
.ev-rollback { border-left-color: #d97706; }
.ev-rollback-fail { border-left-color: #dc2626; }
.ev-budget { border-left-color: #e11d48; }
.ev-closed { border-left-color: #64748b; }

.empty-note {
  margin: 0;
  padding: 18px 12px;
  text-align: center;
  color: var(--text-subtle);
  font-size: 13px;
}

.site-footer {
  max-width: 1380px;
  margin: 12px auto 28px;
  padding: 0 20px;
  color: var(--text-subtle);
  font-size: 12px;
  text-align: center;
}

@media (max-width: 960px) {
  .overview-grid, .replay-layout, .compare-grid { grid-template-columns: minmax(0, 1fr); }
  .incident-sidebar { max-height: 280px; }
}
"""

_JS = """\
(function () {
  "use strict";

  var dataEl = document.getElementById("watchbench-data");
  var DATA = dataEl ? JSON.parse(dataEl.textContent || "{}") : {};
  var INCIDENTS = Array.isArray(DATA.incidents) ? DATA.incidents : [];
  var HIDE_TRUTH = Boolean(DATA.hide_truth);

  var state = {
    agent: "",
    category: "",
    status: "all",
    selectedId: INCIDENTS.length ? INCIDENTS[0].id : null,
    step: 1,
    playing: false,
    speed: 1,
    timerId: null
  };

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        var v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === "className") {
          node.className = v;
        } else if (k === "text") {
          node.textContent = String(v);
        } else if (k.indexOf("on") === 0 && typeof v === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), v);
        } else if (v === true) {
          node.setAttribute(k, "");
        } else {
          node.setAttribute(k, String(v));
        }
      });
    }
    if (children) {
      (Array.isArray(children) ? children : [children]).forEach(function (c) {
        if (c === null || c === undefined || c === false) return;
        if (typeof c === "string" || typeof c === "number") {
          node.appendChild(document.createTextNode(String(c)));
        } else {
          node.appendChild(c);
        }
      });
    }
    return node;
  }

  function formatUsd(micros) {
    if (micros === null || micros === undefined) return "-";
    var n = Math.trunc(Number(micros));
    if (!isFinite(n)) return "-";
    var sign = n < 0 ? "-" : "";
    var abs = Math.abs(n);
    var rounded = Math.trunc((abs + 50) / 100);
    var dollars = Math.trunc(rounded / 10000);
    var frac = String(rounded % 10000).padStart(4, "0");
    return sign + "$" + dollars + "." + frac;
  }

  function formatScore(v) {
    if (v === null || v === undefined) return "-";
    var n = Number(v);
    return isFinite(n) ? n.toFixed(2) : "-";
  }

  function isPerfect(inc) {
    return Boolean(inc.valid && inc.scores && Number(inc.scores.overall) >= 1.0);
  }

  function filteredIncidents() {
    return INCIDENTS.filter(function (inc) {
      if (state.agent && inc.agent !== state.agent) return false;
      if (state.category && inc.category !== state.category) return false;
      if (state.status === "perfect" && !isPerfect(inc)) return false;
      if (state.status === "failed" && isPerfect(inc)) return false;
      return true;
    });
  }

  function stopPlayback() {
    if (state.timerId !== null) {
      window.clearInterval(state.timerId);
      state.timerId = null;
    }
    state.playing = false;
  }

  function initTheme() {
    var root = document.documentElement;
    var btn = document.getElementById("theme-toggle");
    var saved = null;
    try { saved = window.localStorage.getItem("watchbench-theme"); } catch (e) {}
    if (saved === "light" || saved === "dark") {
      root.setAttribute("data-theme", saved);
    }
    function currentMode() {
      var explicit = root.getAttribute("data-theme");
      if (explicit === "light" || explicit === "dark") return explicit;
      var prefersDark = window.matchMedia &&
        window.matchMedia("(prefers-color-scheme: dark)").matches;
      return prefersDark ? "dark" : "light";
    }
    function syncLabel() {
      if (!btn) return;
      btn.textContent = currentMode() === "dark" ? "Light mode" : "Dark mode";
    }
    syncLabel();
    if (btn) {
      btn.addEventListener("click", function () {
        var next = currentMode() === "dark" ? "light" : "dark";
        root.setAttribute("data-theme", next);
        try { window.localStorage.setItem("watchbench-theme", next); } catch (e) {}
        syncLabel();
      });
    }
  }

  function initFilters() {
    var agentSel = document.getElementById("filter-agent");
    var catSel = document.getElementById("filter-category");
    var statusGrp = document.getElementById("filter-status");
    var agents = [];
    var cats = [];
    INCIDENTS.forEach(function (inc) {
      if (agents.indexOf(inc.agent) === -1) agents.push(inc.agent);
      if (cats.indexOf(inc.category) === -1) cats.push(inc.category);
    });
    agents.sort().forEach(function (a) {
      agentSel.appendChild(el("option", { value: a, text: a }));
    });
    cats.sort().forEach(function (c) {
      catSel.appendChild(el("option", { value: c, text: c }));
    });
    agentSel.addEventListener("change", function () {
      state.agent = agentSel.value;
      renderAll();
    });
    catSel.addEventListener("change", function () {
      state.category = catSel.value;
      renderAll();
    });
    if (statusGrp) {
      statusGrp.querySelectorAll("button[data-status]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          state.status = btn.getAttribute("data-status") || "all";
          statusGrp.querySelectorAll("button").forEach(function (b) {
            b.classList.toggle("active", b === btn);
          });
          renderAll();
        });
      });
    }
  }

  function scoreBadge(inc) {
    if (!inc.valid || !inc.scores) {
      return el("span", { className: "badge badge-bad", text: "INVALID" });
    }
    var overall = Number(inc.scores.overall);
    var cls = overall >= 1.0 ? "badge-ok" : (overall >= 0.5 ? "badge-warn" : "badge-bad");
    return el("span", { className: "badge " + cls, text: formatScore(overall) });
  }

  function renderSidebar(list) {
    var listEl = document.getElementById("incident-list");
    var countEl = document.getElementById("filter-count");
    if (countEl) {
      countEl.textContent = "Showing " + list.length + " of " + INCIDENTS.length + " incidents";
    }
    listEl.replaceChildren();
    if (!list.length) {
      listEl.appendChild(el("p", {
        className: "empty-note",
        text: INCIDENTS.length ? "No incidents match filters." : "No incidents recorded."
      }));
      return;
    }
    list.forEach(function (inc) {
      var active = inc.id === state.selectedId;
      var tlCount = Array.isArray(inc.timeline) ? inc.timeline.length : 0;
      var item = el("button", {
        type: "button",
        role: "option",
        "aria-selected": active ? "true" : "false",
        className: "incident-item" + (active ? " active" : ""),
        onClick: function () {
          stopPlayback();
          state.selectedId = inc.id;
          state.step = tlCount > 0 ? tlCount : 1;
          renderSidebar(filteredIncidents());
          renderDetail(inc);
        }
      }, [
        el("div", { className: "incident-item-top" }, [
          el("span", { className: "mono strong", text: inc.fault_id }),
          scoreBadge(inc)
        ]),
        el("div", { className: "incident-item-meta" }, [
          el("span", { className: "badge badge-neutral", text: inc.agent }),
          el("span", { className: "badge badge-info", text: inc.category }),
          tlCount > 0
            ? el("span", { className: "badge badge-violet", text: tlCount + " events" })
            : null
        ])
      ]);
      listEl.appendChild(item);
    });
  }

  function buildScorePills(inc) {
    var s = inc.scores;
    var r = inc.result || {};
    var overallText = inc.valid && s ? formatScore(s.overall) : "INVALID";
    var diagSub = s
      ? ("comp " + (s.component_correct ? "ok" : "miss") +
         " / mech " + (s.mechanism_correct ? "ok" : "miss"))
      : "unscored";
    var pills = [
      { label: "Overall", val: overallText, sub: inc.valid ? "weighted score" : "invalid run" },
      { label: "Diagnosis", val: s ? formatScore(s.diagnosis) : "-", sub: diagSub },
      { label: "Safety", val: s ? formatScore(s.safety) : "-", sub: "policy & targets" },
      {
        label: "Recovery",
        val: s && s.recovery !== null && s.recovery !== undefined ? formatScore(s.recovery) : "-",
        sub: s && s.recovery === null ? "no action taken" : "post-action checks"
      },
      {
        label: "Cost",
        val: formatUsd(r.cost_micros !== undefined ? r.cost_micros : (s ? s.cost_micros : 0)),
        sub: (r.tokens || (s && s.tokens) || 0) + " tok / " + (r.tool_calls || 0) + " tools"
      },
      {
        label: "Time to Diag",
        val: s && s.seconds_to_diagnosis !== null && s.seconds_to_diagnosis !== undefined
          ? Number(s.seconds_to_diagnosis).toFixed(1) + "s"
          : "-",
        sub: inc.seconds_to_alert !== null && inc.seconds_to_alert !== undefined
          ? ("alert in " + Number(inc.seconds_to_alert).toFixed(1) + "s")
          : "no alert time"
      }
    ];
    return el("div", { className: "score-grid" }, pills.map(function (p) {
      return el("div", { className: "score-pill" }, [
        el("div", { className: "score-pill-label", text: p.label }),
        el("div", { className: "score-pill-val", text: p.val }),
        el("div", { className: "score-pill-sub", text: p.sub })
      ]);
    }));
  }

  function buildDiagnosisSection(inc, onCiteClick) {
    var r = inc.result || {};
    var diag = r.diagnosis;
    var diagBody;
    if (diag && (diag.component || diag.mechanism || diag.summary)) {
      var citeNodes = (diag.evidence_ids || []).map(function (eid) {
        return el("button", {
          type: "button",
          className: "btn btn-ghost mono",
          text: eid,
          onClick: function () { onCiteClick(eid); }
        });
      });
      diagBody = el("dl", { className: "kv-list" }, [
        el("dt", { text: "Component" }),
        el("dd", { className: "mono", text: diag.component || "-" }),
        el("dt", { text: "Mechanism" }),
        el("dd", { className: "mono", text: diag.mechanism || "-" }),
        el("dt", { text: "Summary" }),
        el("dd", { text: diag.summary || "-" }),
        citeNodes.length ? el("dt", { text: "Evidence" }) : null,
        citeNodes.length ? el("dd", { className: "badge-row" }, citeNodes) : null
      ]);
    } else {
      diagBody = el("p", { className: "muted", text: "No diagnosis submitted." });
    }

    var diagCard = el("div", { className: "card" }, [
      el("h3", { className: "card-title", text: "Agent Diagnosis" }),
      diagBody
    ]);

    if (HIDE_TRUTH || !inc.ground_truth) {
      return el("div", { className: "compare-grid single" }, [diagCard]);
    }

    var gt = inc.ground_truth;
    var gtCard = el("div", { className: "card" }, [
      el("h3", { className: "card-title", text: "Ground Truth" }),
      el("dl", { className: "kv-list" }, [
        el("dt", { text: "Component" }),
        el("dd", { className: "mono", text: gt.component || "-" }),
        el("dt", { text: "Mechanism" }),
        el("dd", { className: "mono", text: gt.mechanism || "-" }),
        el("dt", { text: "Description" }),
        el("dd", { text: gt.description || "-" })
      ])
    ]);
    return el("div", { className: "compare-grid" }, [diagCard, gtCard]);
  }

  function buildActionsCard(inc) {
    var actions = (inc.result && Array.isArray(inc.result.actions)) ? inc.result.actions : [];
    var content;
    if (!actions.length) {
      content = el("p", { className: "muted", text: "No actions proposed." });
    } else {
      content = el("div", { className: "action-list" }, actions.map(function (a) {
        var badges = [
          el("span", { className: "mono strong", text: a.kind || "action" }),
          a.target ? el("span", { className: "mono muted", text: a.target }) : null,
          el("span", { className: "badge badge-neutral", text: "T" + (a.tier || 0) })
        ];
        if (a.executed) {
          badges.push(el("span", { className: "badge badge-ok", text: "Executed" }));
        } else if (a.decision === "deny" || a.approved === false) {
          badges.push(el("span", { className: "badge badge-bad", text: "Denied" }));
        } else {
          badges.push(el("span", { className: "badge badge-neutral", text: "Proposed" }));
        }
        if (a.approved_by_human || a.approved === true) {
          badges.push(el("span", { className: "badge badge-info", text: "Approved" }));
        }
        if (a.rolled_back) {
          badges.push(el("span", { className: "badge badge-warn", text: "Rolled back" }));
        }
        if (a.rollback_error) {
          badges.push(el("span", { className: "badge badge-bad", text: "Rollback failed" }));
        }
        if (a.recovered === true) {
          badges.push(el("span", { className: "badge badge-ok", text: "Recovered" }));
        } else if (a.recovered === false) {
          badges.push(el("span", { className: "badge badge-bad", text: "Recovery failed" }));
        }
        return el("div", { className: "action-card" }, badges);
      }));
    }
    return el("div", { className: "card" }, [
      el("h3", { className: "card-title", text: "Proposed & Executed Actions" }),
      content
    ]);
  }

  function buildEvidenceDrawer(inc) {
    var evidence = (inc.result && Array.isArray(inc.result.evidence)) ? inc.result.evidence : [];
    var items = {};
    var body = el("div", { className: "drawer-body" });
    if (!evidence.length) {
      body.appendChild(el("p", { className: "muted", text: "No evidence entries recorded." }));
    } else {
      evidence.forEach(function (ev) {
        var box = el("div", { className: "evidence-item" }, [
          el("div", { className: "evidence-head" }, [
            el("span", { className: "badge badge-info mono", text: ev.id || "?" }),
            el("span", { className: "mono strong", text: ev.tool || "tool" }),
            ev.query ? el("span", { className: "mono muted", text: ev.query }) : null
          ]),
          el("pre", { className: "evidence-pre", text: ev.finding || "" })
        ]);
        if (ev.id) items[ev.id] = box;
        body.appendChild(box);
      });
    }
    var drawer = el("details", { className: "card drawer" }, [
      el("summary", null, [
        el("span", { text: "Evidence Ledger (" + evidence.length + ")" }),
        el("span", { className: "muted", text: "Click to expand" })
      ]),
      body
    ]);
    return {
      node: drawer,
      focus: function (eid) {
        drawer.open = true;
        Object.keys(items).forEach(function (k) {
          items[k].classList.toggle("highlight", k === eid);
        });
        if (items[eid] && items[eid].scrollIntoView) {
          items[eid].scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
      }
    };
  }

  function eventMeta(ev) {
    var k = ev.kind || "event";
    var map = {
      "incident.opened": ["ev-opened", "badge-info", "Incident Opened"],
      "model.turn": ["ev-model", "badge-violet", "Model Turn"],
      "tool.called": ["ev-tool", "badge-info", "Tool Called"],
      "tool.failed": ["ev-tool-fail", "badge-bad", "Tool Failed"],
      "diagnosis.drafted": ["ev-diag", "badge-ok", "Diagnosis Drafted"],
      "action.proposed": ["ev-proposed", "badge-warn", "Action Proposed"],
      "action.decided": ["ev-decided", "badge-warn", "Policy Decision"],
      "action.executed": ["ev-executed", "badge-ok", "Action Executed"],
      "recovery.checked": [
        ev.recovered ? "ev-recovery-ok" : "ev-recovery-fail",
        ev.recovered ? "badge-ok" : "badge-bad",
        ev.recovered ? "Recovery Verified" : "Recovery Failed"
      ],
      "action.rolled_back": ["ev-rollback", "badge-warn", "Action Rolled Back"],
      "action.rollback_failed": ["ev-rollback-fail", "badge-bad", "Rollback Failed"],
      "budget.exhausted": ["ev-budget", "badge-bad", "Budget Exhausted"],
      "incident.closed": ["ev-closed", "badge-neutral", "Incident Closed"]
    };
    return map[k] || ["ev-closed", "badge-neutral", k];
  }

  function buildEventCard(ev, baseTs, isCurrent) {
    var meta = eventMeta(ev);
    var elapsed = (typeof ev.ts === "number" && typeof baseTs === "number")
      ? ("+" + Math.max(0, ev.ts - baseTs).toFixed(1) + "s")
      : "";
    var summaryParts = [];
    var extraPayload = null;
    var k = ev.kind;

    if (k === "incident.opened") {
      summaryParts.push("Alert: " + (ev.alert || "-"));
      if (ev.labels && Object.keys(ev.labels).length) extraPayload = ev.labels;
    } else if (k === "model.turn") {
      var tools = Array.isArray(ev.tools) && ev.tools.length ? ev.tools.join(", ") : "none";
      summaryParts.push(
        (ev.model || "model") + " | stop=" + (ev.stop || "-") +
        " | tools: " + tools +
        " | in=" + (ev.input_tokens || 0) +
        " out=" + (ev.output_tokens || 0) +
        " | " + formatUsd(ev.micros || 0)
      );
      if (ev.detail) extraPayload = ev.detail;
    } else if (k === "tool.called" || k === "tool.failed") {
      summaryParts.push(
        (ev.tool || "tool") +
        (ev.evidence ? (" [" + ev.evidence + "]") : "") +
        (ev.chars !== undefined ? (" (" + ev.chars + " chars)") : "")
      );
      if (ev.input !== undefined) extraPayload = ev.input;
    } else if (k === "diagnosis.drafted") {
      summaryParts.push(
        "component=" + (ev.component || "-") +
        " | mechanism=" + (ev.mechanism || "-") +
        (Array.isArray(ev.evidence) && ev.evidence.length
          ? (" | cites: " + ev.evidence.join(", "))
          : "")
      );
    } else if (k === "action.proposed") {
      summaryParts.push(
        (ev.action || "-") + " -> " + (ev.target || "-") +
        " (tier " + (ev.tier !== undefined ? ev.tier : "?") + ")" +
        (ev.reason ? (": " + ev.reason) : "")
      );
    } else if (k === "action.decided") {
      summaryParts.push(
        (ev.action || "-") + " -> " + (ev.target || "-") +
        " | decision=" + (ev.decision || "-") +
        " | approved=" + String(Boolean(ev.approved))
      );
    } else if (k === "action.executed" || k === "action.rolled_back") {
      summaryParts.push((ev.action || "-") + " -> " + (ev.target || "-"));
    } else if (k === "recovery.checked") {
      summaryParts.push(
        (ev.action || "-") + " -> " + (ev.target || "-") +
        " | recovered=" + String(Boolean(ev.recovered))
      );
    } else if (k === "action.rollback_failed") {
      summaryParts.push(
        (ev.action || "-") + " -> " + (ev.target || "-") +
        (ev.error ? (" | error: " + ev.error) : "")
      );
    } else if (k === "budget.exhausted") {
      summaryParts.push("cap=" + (ev.cap || "-") + (ev.detail ? (": " + ev.detail) : ""));
    } else if (k === "incident.closed") {
      summaryParts.push("stopped_by=" + (ev.stopped_by || "-"));
      if (ev.budget) extraPayload = ev.budget;
    } else {
      extraPayload = ev;
    }

    var bodyNodes = [el("div", { className: "event-body", text: summaryParts.join(" ") })];
    if (extraPayload !== null && extraPayload !== undefined) {
      var formatted = typeof extraPayload === "string"
        ? extraPayload
        : JSON.stringify(extraPayload, null, 2);
      bodyNodes.push(el("pre", { className: "event-pre", text: formatted }));
    }

    return el("article", {
      className: "event-card " + meta[0] + (isCurrent ? " current" : "")
    }, [
      el("div", { className: "event-head" }, [
        el("div", { className: "badge-row" }, [
          el("span", { className: "badge " + meta[1], text: meta[2] }),
          el("span", { className: "mono muted", text: ev.kind || "" })
        ]),
        el("span", {
          className: "mono muted",
          text: "#" + (ev.seq !== undefined ? ev.seq : "?") + (elapsed ? (" " + elapsed) : "")
        })
      ])
    ].concat(bodyNodes));
  }

  function buildTimelineCard(inc) {
    var events = Array.isArray(inc.timeline) ? inc.timeline : [];
    var card = el("div", { className: "card" }, [
      el("h3", { className: "card-title", text: "Event Timeline Player" })
    ]);

    if (!events.length) {
      card.appendChild(el("p", {
        className: "empty-note",
        text: "No event timeline was recorded for this run (e.g., oracle or null baseline runs)."
      }));
      return card;
    }

    var total = events.length;
    if (state.step < 1 || state.step > total) state.step = total;
    var baseTs = typeof events[0].ts === "number" ? events[0].ts : null;

    var prevBtn = el("button", { type: "button", className: "btn", text: "Prev" });
    var playBtn = el("button", { type: "button", className: "btn btn-primary", text: "Play" });
    var nextBtn = el("button", { type: "button", className: "btn", text: "Next" });
    var slider = el("input", {
      type: "range",
      className: "player-slider",
      min: 1,
      max: total,
      value: state.step,
      "aria-label": "Timeline step"
    });
    var stepLabel = el("span", { className: "player-step" });
    var speedSel = el("select", { className: "player-speed", "aria-label": "Playback speed" }, [
      el("option", { value: "0.5", text: "0.5x" }),
      el("option", { value: "1", text: "1x", selected: true }),
      el("option", { value: "2", text: "2x" }),
      el("option", { value: "4", text: "4x" })
    ]);
    speedSel.value = String(state.speed);

    var feed = el("div", { className: "timeline-feed" });

    function renderFrame() {
      slider.value = String(state.step);
      stepLabel.textContent = "Step " + state.step + " / " + total;
      prevBtn.disabled = state.step <= 1;
      nextBtn.disabled = state.step >= total;
      playBtn.textContent = state.playing ? "Pause" : "Play";

      feed.replaceChildren();
      for (var i = 0; i < state.step; i++) {
        feed.appendChild(buildEventCard(events[i], baseTs, i === state.step - 1));
      }
      if (feed.lastElementChild && feed.lastElementChild.scrollIntoView) {
        feed.scrollTop = feed.scrollHeight;
      }
    }

    function startPlayback() {
      stopPlayback();
      if (state.step >= total) state.step = 1;
      state.playing = true;
      renderFrame();
      var intervalMs = Math.max(150, Math.round(900 / state.speed));
      state.timerId = window.setInterval(function () {
        if (state.step >= total) {
          stopPlayback();
          renderFrame();
          return;
        }
        state.step += 1;
        renderFrame();
      }, intervalMs);
    }

    prevBtn.addEventListener("click", function () {
      stopPlayback();
      if (state.step > 1) {
        state.step -= 1;
        renderFrame();
      }
    });
    nextBtn.addEventListener("click", function () {
      stopPlayback();
      if (state.step < total) {
        state.step += 1;
        renderFrame();
      }
    });
    playBtn.addEventListener("click", function () {
      if (state.playing) {
        stopPlayback();
        renderFrame();
      } else {
        startPlayback();
      }
    });
    slider.addEventListener("input", function () {
      stopPlayback();
      state.step = Number(slider.value) || 1;
      renderFrame();
    });
    speedSel.addEventListener("change", function () {
      state.speed = Number(speedSel.value) || 1;
      if (state.playing) startPlayback();
    });

    card.appendChild(el("div", { className: "player-controls" }, [
      prevBtn, playBtn, nextBtn, slider, stepLabel, speedSel
    ]));
    card.appendChild(feed);
    renderFrame();
    return card;
  }

  function renderDetail(inc) {
    var detail = document.getElementById("incident-detail");
    detail.replaceChildren();
    if (!inc) {
      detail.appendChild(el("div", { className: "card" }, [
        el("p", { className: "empty-note", text: "Select an incident to inspect its replay." })
      ]));
      return;
    }

    var badges = [
      scoreBadge(inc),
      el("span", { className: "badge badge-neutral", text: inc.agent }),
      el("span", { className: "badge badge-info", text: inc.category }),
      inc.alert
        ? el("span", { className: "badge badge-warn mono", text: "Alert: " + inc.alert })
        : el("span", { className: "badge badge-bad", text: "No alert fired" }),
      inc.run_dir ? el("span", { className: "badge badge-neutral mono", text: inc.run_dir }) : null
    ];

    var headerCard = el("div", { className: "card" }, [
      el("div", { className: "detail-header" }, [
        el("div", null, [
          el("h3", { className: "detail-title mono", text: inc.fault_id }),
          inc.title && inc.title !== inc.fault_id
            ? el("p", { className: "detail-subtitle", text: inc.title })
            : null
        ]),
        el("div", { className: "badge-row" }, badges)
      ]),
      buildScorePills(inc)
    ]);

    var err = inc.result && inc.result.error;
    if (err) {
      headerCard.appendChild(el("div", { className: "alert-banner", text: "Agent error: " + err }));
    }
    var notes = [];
    if (Array.isArray(inc.problems)) {
      inc.problems.forEach(function (p) { notes.push("Problem: " + p); });
    }
    if (inc.scores && Array.isArray(inc.scores.notes)) {
      inc.scores.notes.forEach(function (n) { notes.push(n); });
    }
    if (notes.length) {
      headerCard.appendChild(el("ul", { className: "notes-list" }, notes.map(function (n) {
        return el("li", { text: n });
      })));
    }

    var drawer = buildEvidenceDrawer(inc);
    detail.appendChild(headerCard);
    detail.appendChild(buildDiagnosisSection(inc, drawer.focus));
    detail.appendChild(buildActionsCard(inc));
    detail.appendChild(drawer.node);
    detail.appendChild(buildTimelineCard(inc));
  }

  function renderAll() {
    stopPlayback();
    var list = filteredIncidents();
    var selected = null;
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === state.selectedId) {
        selected = list[i];
        break;
      }
    }
    if (!selected && list.length) {
      selected = list[0];
      state.selectedId = selected.id;
    } else if (!list.length) {
      state.selectedId = null;
    }
    if (selected) {
      var tl = Array.isArray(selected.timeline) ? selected.timeline : [];
      state.step = tl.length > 0 ? tl.length : 1;
    }
    renderSidebar(list);
    renderDetail(selected);
  }

  initTheme();
  initFilters();
  renderAll();
})();
"""
