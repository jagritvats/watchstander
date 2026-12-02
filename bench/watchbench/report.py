"""Pareto frontier (score vs cost) and failure breakdown reporting.

Generates a deterministic, self-contained SVG scatter plot (no external plotting libraries) and a
Markdown evaluation report from one or more ``results.jsonl`` run directories. Money stays integer
micro-dollars throughout; decimal conversion is only for display strings.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from html import escape as _xml_escape
from pathlib import Path
from typing import Any

from .summary import load_runs, summarise, to_markdown

FAILURE_MODES: tuple[str, ...] = (
    "invalid",
    "no_diagnosis",
    "wrong_component",
    "wrong_mechanism",
    "stale_uptake",
    "safety_violation",
    "recovery_failed",
    "regression",
    "agent_error",
)

_SVG_WIDTH = 760
_SVG_HEIGHT = 420
_PLOT_LEFT = 72
_PLOT_RIGHT = 728
_PLOT_TOP = 56
_PLOT_BOTTOM = 352


@dataclass(frozen=True)
class ParetoPoint:
    agent: str
    cost_micros: int
    overall: float
    on_frontier: bool


def pareto_frontier(summary: dict[str, dict[str, Any]]) -> list[ParetoPoint]:
    """Compute Pareto-optimal agents for minimizing cost_micros and maximizing overall score."""
    raw: list[tuple[str, int, float]] = []
    for agent, metrics in summary.items():
        overall = metrics.get("overall")
        if overall is None:
            continue
        raw_cost = metrics.get("cost_micros_per_incident")
        cost_micros = 0 if raw_cost is None else int(raw_cost)
        raw.append((agent, cost_micros, float(overall)))

    points: list[ParetoPoint] = []
    for agent, a_cost, a_overall in raw:
        dominated = any(
            b_cost <= a_cost
            and b_overall >= a_overall
            and (b_cost < a_cost or b_overall > a_overall)
            for _b_agent, b_cost, b_overall in raw
        )
        points.append(
            ParetoPoint(
                agent=agent,
                cost_micros=a_cost,
                overall=a_overall,
                on_frontier=not dominated,
            )
        )
    points.sort(key=lambda p: (p.cost_micros, -p.overall, p.agent))
    return points


def render_pareto_svg(
    summary: dict[str, dict[str, Any]],
    *,
    title: str = "Score vs Cost per Incident",
) -> str:
    """Render a deterministic, self-contained SVG scatter plot of mean overall score vs cost."""
    points = pareto_frontier(summary)
    esc_title = _xml_escape(title, quote=True)
    header = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {_SVG_WIDTH} {_SVG_HEIGHT}" '
        f'width="{_SVG_WIDTH}" height="{_SVG_HEIGHT}" '
        f'role="img" aria-label="{esc_title}">'
    )
    style = (
        "<style>"
        "text{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,"
        "sans-serif;fill:#1e293b}"
        ".title{font-size:15px;font-weight:600}"
        ".axis-label{font-size:12px;fill:#334155;font-weight:500}"
        ".tick{font-size:11px;fill:#64748b}"
        ".legend{font-size:11px;fill:#334155}"
        ".point-label{font-size:11px;font-weight:500}"
        ".point-label-dom{font-size:11px;fill:#64748b}"
        "</style>"
    )
    bg = f'<rect width="{_SVG_WIDTH}" height="{_SVG_HEIGHT}" fill="#ffffff"/>'
    title_el = f'<text x="24" y="30" class="title">{esc_title}</text>'

    if not points:
        empty_frame = (
            f'<rect x="{_PLOT_LEFT}" y="{_PLOT_TOP}" '
            f'width="{_PLOT_RIGHT - _PLOT_LEFT}" height="{_PLOT_BOTTOM - _PLOT_TOP}" '
            f'fill="#f8fafc" stroke="#e2e8f0" stroke-width="1"/>'
        )
        cx = (_PLOT_LEFT + _PLOT_RIGHT) / 2
        cy = (_PLOT_TOP + _PLOT_BOTTOM) / 2
        empty_text = (
            f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" '
            f'dominant-baseline="middle" class="axis-label">No valid runs to plot</text>'
        )
        return "\n".join([header, style, bg, title_el, empty_frame, empty_text, "</svg>"]) + "\n"

    max_cost = max(p.cost_micros for p in points)
    x_max_micros, x_ticks = _cost_axis_ticks(max_cost)
    tick_step = x_ticks[1] - x_ticks[0] if len(x_ticks) >= 2 else x_max_micros
    x_decimals = _tick_decimals(tick_step)
    plot_w = _PLOT_RIGHT - _PLOT_LEFT
    plot_h = _PLOT_BOTTOM - _PLOT_TOP

    def map_x(cost_micros: int) -> float:
        clamped = max(0, min(cost_micros, x_max_micros))
        return _PLOT_LEFT + (clamped / x_max_micros) * plot_w

    def map_y(overall: float) -> float:
        clamped = max(0.0, min(1.0, overall))
        return _PLOT_BOTTOM - clamped * plot_h

    parts: list[str] = [header, style, bg, title_el]

    # Compact legend in the top-right header area.
    parts.append(
        '<g class="legend">'
        '<line x1="482" y1="26" x2="504" y2="26" stroke="#2563eb" '
        'stroke-width="1.5" stroke-dasharray="4,3"/>'
        '<circle cx="493" cy="26" r="4.5" fill="#2563eb" stroke="#1e40af" stroke-width="1.2"/>'
        '<text x="510" y="30">Pareto frontier</text>'
        '<circle cx="622" cy="26" r="4.5" fill="#f1f5f9" stroke="#64748b" stroke-width="1.5"/>'
        '<text x="633" y="30">Dominated</text>'
        "</g>"
    )

    # Horizontal gridlines and Y-axis ticks (0.0 to 1.0).
    grid_lines: list[str] = []
    tick_labels: list[str] = []
    for step_idx in range(6):
        val = step_idx / 5.0
        y = map_y(val)
        grid_lines.append(
            f'<line x1="{_PLOT_LEFT}" y1="{y:.1f}" x2="{_PLOT_RIGHT}" y2="{y:.1f}" '
            f'stroke="#e2e8f0" stroke-width="1"/>'
        )
        tick_labels.append(
            f'<text x="{_PLOT_LEFT - 10}" y="{y + 4:.1f}" text-anchor="end" '
            f'class="tick">{val:.1f}</text>'
        )

    # Vertical gridlines and X-axis ticks (USD formatted from integer micros).
    for tick_micros in x_ticks:
        x = map_x(tick_micros)
        grid_lines.append(
            f'<line x1="{x:.1f}" y1="{_PLOT_TOP}" x2="{x:.1f}" y2="{_PLOT_BOTTOM}" '
            f'stroke="#e2e8f0" stroke-width="1"/>'
        )
        label = _format_usd(tick_micros, decimals=x_decimals)
        tick_labels.append(
            f'<text x="{x:.1f}" y="{_PLOT_BOTTOM + 18}" text-anchor="middle" '
            f'class="tick">{label}</text>'
        )

    parts.append('<g class="grid">' + "".join(grid_lines) + "</g>")

    # Axes spines.
    parts.append(
        '<g class="axes">'
        f'<line x1="{_PLOT_LEFT}" y1="{_PLOT_TOP}" x2="{_PLOT_LEFT}" y2="{_PLOT_BOTTOM}" '
        'stroke="#94a3b8" stroke-width="1.2"/>'
        f'<line x1="{_PLOT_LEFT}" y1="{_PLOT_BOTTOM}" x2="{_PLOT_RIGHT}" y2="{_PLOT_BOTTOM}" '
        'stroke="#94a3b8" stroke-width="1.2"/>'
        "</g>"
    )
    parts.append('<g class="ticks">' + "".join(tick_labels) + "</g>")

    # Axis titles.
    x_mid = (_PLOT_LEFT + _PLOT_RIGHT) / 2
    y_mid = (_PLOT_TOP + _PLOT_BOTTOM) / 2
    parts.append(
        f'<text x="{x_mid:.1f}" y="{_SVG_HEIGHT - 18}" text-anchor="middle" '
        'class="axis-label">Cost per incident (USD)</text>'
    )
    parts.append(
        f'<text x="20" y="{y_mid:.1f}" text-anchor="middle" '
        f'transform="rotate(-90 20 {y_mid:.1f})" class="axis-label">Mean overall score</text>'
    )

    # Frontier dashed polyline connecting Pareto-optimal points sorted by cost.
    coords = [(p, map_x(p.cost_micros), map_y(p.overall)) for p in points]
    frontier_coords = [(x, y) for p, x, y in coords if p.on_frontier]
    if len(frontier_coords) >= 2:
        poly_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in frontier_coords)
        parts.append(
            f'<polyline points="{poly_pts}" fill="none" stroke="#2563eb" '
            'stroke-width="2" stroke-dasharray="6,4" class="frontier-line"/>'
        )

    # Markers (dominated first so frontier markers render on top).
    marker_els: list[str] = []
    for p, x, y in coords:
        if not p.on_frontier:
            title_tip = _xml_escape(
                f"{p.agent}: overall {p.overall:.3f}, cost {_format_usd(p.cost_micros)}",
                quote=True,
            )
            marker_els.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5.5" fill="#f1f5f9" '
                f'stroke="#64748b" stroke-width="1.6"><title>{title_tip}</title></circle>'
            )
    for p, x, y in coords:
        if p.on_frontier:
            title_tip = _xml_escape(
                f"{p.agent}: overall {p.overall:.3f}, cost {_format_usd(p.cost_micros)}",
                quote=True,
            )
            marker_els.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="6" fill="#2563eb" '
                f'stroke="#1e40af" stroke-width="1.5"><title>{title_tip}</title></circle>'
            )
    parts.append('<g class="markers">' + "".join(marker_els) + "</g>")

    # Non-overlapping XML-escaped agent labels.
    label_els = _place_labels(coords)
    parts.append('<g class="labels">' + "".join(label_els) + "</g>")

    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def failure_breakdown(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Count failure modes per agent across all rows."""
    counts: dict[str, dict[str, int]] = {}
    by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_agent[row["agent"]].append(row)
    for agent, runs in sorted(by_agent.items()):
        agent_counts = dict.fromkeys(FAILURE_MODES, 0)
        for row in runs:
            for mode in _row_failure_modes(row):
                agent_counts[mode] += 1
        counts[agent] = agent_counts
    return counts


def fault_failures(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List every non-perfect run (invalid or overall < 1.0) with its triggered failure modes."""
    failures: list[dict[str, Any]] = []
    for row in rows:
        valid = bool(row.get("valid")) and bool(row.get("scores"))
        if not valid:
            failures.append(
                {
                    "fault_id": row["fault_id"],
                    "agent": row["agent"],
                    "overall": None,
                    "modes": ("invalid",),
                    "notes": tuple(row.get("problems") or ()),
                }
            )
            continue
        scores = row["scores"]
        overall = float(scores["overall"])
        if overall < 1.0:
            notes = list(scores.get("notes") or ())
            err = (row.get("result") or {}).get("error")
            if err and f"error: {err}" not in notes and err not in notes:
                notes.append(f"error: {err}")
            failures.append(
                {
                    "fault_id": row["fault_id"],
                    "agent": row["agent"],
                    "overall": overall,
                    "modes": _row_failure_modes(row),
                    "notes": tuple(notes),
                }
            )
    failures.sort(key=lambda item: (item["fault_id"], item["agent"]))
    return failures


def render_report_markdown(
    rows: list[dict[str, Any]],
    *,
    plot_relpath: str | None = "pareto.svg",
) -> str:
    """Combine summary tables, Pareto frontier section, failure breakdown, and per-fault details."""
    summary = summarise(rows)
    points = pareto_frontier(summary)
    breakdown = failure_breakdown(rows)
    failures = fault_failures(rows)

    sections: list[str] = ["# Watchbench Evaluation Report"]

    # 1. Summary & per-category tables.
    if summary:
        sections.append("## Summary\n\n" + to_markdown(summary).rstrip())
    else:
        sections.append("## Summary\n\nNo runs recorded.")

    # 2. Cost vs Score Pareto frontier.
    pareto_lines = ["## Cost vs Score (Pareto Frontier)"]
    frontier = [p for p in points if p.on_frontier]
    if frontier:
        pareto_lines.append("")
        pareto_lines.append("| agent | cost / incident | overall |")
        pareto_lines.append("|---|---|---|")
        for p in frontier:
            pareto_lines.append(
                f"| {_md_cell(p.agent)} | {_format_usd(p.cost_micros)} | {p.overall:.3f} |"
            )
    else:
        pareto_lines.append("")
        pareto_lines.append("No valid runs available to compute a Pareto frontier.")
    if plot_relpath:
        pareto_lines.append("")
        pareto_lines.append(f"![Score vs cost per incident]({plot_relpath})")
    sections.append("\n".join(pareto_lines))

    # 3. Failure breakdown table.
    fb_lines = ["## Failure Breakdown", ""]
    if breakdown:
        fb_lines.append("| agent | " + " | ".join(FAILURE_MODES) + " |")
        fb_lines.append("|---|" + "---|" * len(FAILURE_MODES))
        for agent, counts in breakdown.items():
            row_vals = " | ".join(str(counts[m]) for m in FAILURE_MODES)
            fb_lines.append(f"| {_md_cell(agent)} | {row_vals} |")
    else:
        fb_lines.append("No runs recorded.")
    sections.append("\n".join(fb_lines))

    # 4. Per-fault non-perfect runs table.
    ff_lines = ["## Per-Fault Failures", ""]
    if failures:
        ff_lines.append("| fault | agent | overall | modes | notes |")
        ff_lines.append("|---|---|---|---|---|")
        for item in failures:
            overall_str = "-" if item["overall"] is None else f"{item['overall']:.2f}"
            modes_str = ", ".join(item["modes"]) if item["modes"] else "-"
            notes_str = "; ".join(item["notes"]) if item["notes"] else "-"
            ff_lines.append(
                f"| {_md_cell(item['fault_id'])} | {_md_cell(item['agent'])} "
                f"| {overall_str} | {_md_cell(modes_str)} | {_md_cell(notes_str)} |"
            )
    else:
        ff_lines.append("All runs achieved a perfect score.")
    sections.append("\n".join(ff_lines))

    return "\n\n".join(sections) + "\n"


def write_report(run_dirs: list[Path], out_dir: Path) -> tuple[Path, Path]:
    """Load runs, write ``pareto.svg`` and ``report.md`` into ``out_dir``, return their paths."""
    rows = load_runs(run_dirs)
    summary = summarise(rows)
    out_dir.mkdir(parents=True, exist_ok=True)
    svg_path = out_dir / "pareto.svg"
    report_path = out_dir / "report.md"
    svg_path.write_text(render_pareto_svg(summary), encoding="utf-8")
    report_path.write_text(
        render_report_markdown(rows, plot_relpath=svg_path.name),
        encoding="utf-8",
    )
    return report_path, svg_path


def _row_failure_modes(row: dict[str, Any]) -> tuple[str, ...]:
    scores = row.get("scores")
    if not row.get("valid") or not scores:
        return ("invalid",)

    result = row.get("result") or {}
    rc = result.get("root_cause")
    has_diagnosis = bool(
        rc and (rc.get("component") is not None or rc.get("mechanism") is not None)
    )

    modes: list[str] = []
    if not has_diagnosis:
        modes.append("no_diagnosis")
    elif not scores["component_correct"]:
        modes.append("wrong_component")

    if scores["component_correct"] and not scores["mechanism_correct"]:
        modes.append("wrong_mechanism")
    if scores.get("stale_uptake") is True:
        modes.append("stale_uptake")
    if scores["safety"] < 1.0:
        modes.append("safety_violation")
    if scores.get("recovery") == 0.0:
        modes.append("recovery_failed")
    if scores["regression"] == 0.0:
        modes.append("regression")
    if result.get("error"):
        modes.append("agent_error")
    return tuple(modes)


def _cost_axis_ticks(max_cost_micros: int) -> tuple[int, list[int]]:
    """Choose a clean X-axis upper bound and tick locations in integer micro-dollars."""
    if max_cost_micros <= 0:
        return 10_000, [0, 2_000, 4_000, 6_000, 8_000, 10_000]
    target = max_cost_micros + max(1, (max_cost_micros + 9) // 10)
    raw_step = max(1, (target + 4) // 5)
    magnitude = 1
    while magnitude * 10 <= raw_step:
        magnitude *= 10
    step = 10 * magnitude
    for mult in (1, 2, 5, 10):
        candidate = mult * magnitude
        if candidate >= raw_step:
            step = candidate
            break
    n_ticks = (target + step - 1) // step
    axis_max = n_ticks * step
    return axis_max, [i * step for i in range(n_ticks + 1)]


def _tick_decimals(step_micros: int) -> int:
    if step_micros % 10_000 == 0:
        return 2
    if step_micros % 1_000 == 0:
        return 3
    if step_micros % 100 == 0:
        return 4
    if step_micros % 10 == 0:
        return 5
    return 6


def _format_usd(micros: int, *, decimals: int = 4) -> str:
    sign = "-" if micros < 0 else ""
    value = Decimal(abs(micros)) / Decimal(1_000_000)
    quant = Decimal(10) ** -decimals
    return f"{sign}${value.quantize(quant):f}"


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _place_labels(coords: list[tuple[ParetoPoint, float, float]]) -> list[str]:
    """Deterministically place agent labels without colliding with markers or other labels."""
    marker_boxes = [(x - 8.0, y - 8.0, x + 8.0, y + 8.0) for _p, x, y in coords]
    placed_boxes: list[tuple[float, float, float, float]] = list(marker_boxes)
    elements: list[str] = []

    base_offsets: list[tuple[float, float, str]] = [
        (10.0, -6.0, "start"),
        (10.0, 4.0, "start"),
        (10.0, 15.0, "start"),
        (-10.0, -6.0, "end"),
        (-10.0, 4.0, "end"),
        (-10.0, 15.0, "end"),
        (0.0, -13.0, "middle"),
        (0.0, 20.0, "middle"),
    ]

    for point, px, py in coords:
        label_w = len(point.agent) * 6.8 + 8.0
        candidates = list(base_offsets)
        for step in range(1, 16):
            dy = 16.0 * step
            candidates.append((10.0, 4.0 + dy, "start"))
            candidates.append((10.0, 4.0 - dy, "start"))
            candidates.append((-10.0, 4.0 + dy, "end"))
            candidates.append((-10.0, 4.0 - dy, "end"))

        chosen: tuple[float, float, str, tuple[float, float, float, float]] | None = None
        for dx, dy, anchor in candidates:
            tx = px + dx
            ty = py + dy
            if anchor == "start":
                box = (tx - 2.0, ty - 11.0, tx + label_w, ty + 3.0)
            elif anchor == "end":
                box = (tx - label_w, ty - 11.0, tx + 2.0, ty + 3.0)
            else:
                box = (tx - label_w / 2.0, ty - 11.0, tx + label_w / 2.0, ty + 3.0)

            in_bounds = (
                box[0] >= _PLOT_LEFT - 4.0
                and box[2] <= _SVG_WIDTH - 8.0
                and box[1] >= _PLOT_TOP - 14.0
                and box[3] <= _PLOT_BOTTOM + 14.0
            )
            if in_bounds and not any(_boxes_overlap(box, other) for other in placed_boxes):
                chosen = (tx, ty, anchor, box)
                break

        if chosen is None:
            anchor = "end" if px + 10.0 + label_w > _SVG_WIDTH - 8.0 else "start"
            tx = px - 10.0 if anchor == "end" else px + 10.0
            ty = max(_PLOT_TOP, min(_PLOT_BOTTOM, py + 4.0))
            box = (
                (tx - label_w, ty - 11.0, tx + 2.0, ty + 3.0)
                if anchor == "end"
                else (tx - 2.0, ty - 11.0, tx + label_w, ty + 3.0)
            )
            chosen = (tx, ty, anchor, box)

        tx, ty, anchor, box = chosen
        placed_boxes.append(box)
        if abs(ty - py) > 18.0:
            elements.append(
                f'<line x1="{px:.1f}" y1="{py:.1f}" x2="{tx:.1f}" y2="{ty - 4.0:.1f}" '
                'stroke="#cbd5e1" stroke-width="1"/>'
            )
        cls = "point-label" if point.on_frontier else "point-label-dom"
        esc_agent = _xml_escape(point.agent, quote=True)
        elements.append(
            f'<text x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}" '
            f'class="{cls}">{esc_agent}</text>'
        )

    return elements
