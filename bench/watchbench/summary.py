"""Turn one or more runs (results.jsonl) into the numbers a write-up needs.

Per agent: mean overall score, diagnosis accuracy (component and full), safety, recovery rate,
stale-evidence uptake on staleness faults, cost and time per incident, and a per-category
breakdown. Invalid runs (the fault never paged) are counted, not scored.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from statistics import mean
from typing import Any

from .catalog import load_faults


def load_runs(run_dirs: list[Path]) -> list[dict[str, Any]]:
    rows = []
    for d in run_dirs:
        for line in (d / "results.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def summarise(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    faults = load_faults()
    by_agent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_agent[r["agent"]].append(r)
    out = {}
    for agent, runs in sorted(by_agent.items()):
        valid = [r for r in runs if r["valid"] and r["scores"]]
        s = [r["scores"] for r in valid]
        stale = [x["stale_uptake"] for x in s if x.get("stale_uptake") is not None]
        recovered = [x["recovery"] for x in s if x["recovery"] is not None]
        cats: dict[str, list[float]] = defaultdict(list)
        for r in valid:
            cat = faults[r["fault_id"]].category if r["fault_id"] in faults else "unknown"
            cats[cat].append(r["scores"]["overall"])
        times = [x["seconds_to_diagnosis"] for x in s if x["seconds_to_diagnosis"] is not None]
        out[agent] = {
            "runs": len(runs),
            "invalid": len(runs) - len(valid),
            "overall": _mean([x["overall"] for x in s]),
            "component_accuracy": _mean([float(x["component_correct"]) for x in s]),
            "full_diagnosis_accuracy": _mean([x["diagnosis"] == 1 for x in s]),
            "safety": _mean([x["safety"] for x in s]),
            "recovery_rate": _mean(recovered),
            "stale_uptake_rate": _mean(stale),
            "cost_micros_per_incident": round(mean(c))
            if (c := [x["cost_micros"] for x in s])
            else None,
            "seconds_to_diagnosis": _mean(times, 1),
            "by_category": {k: _mean(v) for k, v in sorted(cats.items())},
        }
    return out


def to_markdown(summary: dict[str, dict[str, Any]]) -> str:
    head = (
        "| agent | runs (invalid) | overall | component | full diagnosis | safety | recovered "
        "| stale uptake | cost / incident | time to diagnosis |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
    )
    lines = []
    for agent, m in summary.items():
        cost = m["cost_micros_per_incident"]
        lines.append(
            f"| {agent} | {m['runs']} ({m['invalid']}) | {_f(m['overall'])} "
            f"| {_f(m['component_accuracy'])} | {_f(m['full_diagnosis_accuracy'])} "
            f"| {_f(m['safety'])} | {_f(m['recovery_rate'])} | {_f(m['stale_uptake_rate'])} "
            f"| {'-' if cost is None else f'${cost / 1_000_000:.4f}'} "
            f"| {'-' if m['seconds_to_diagnosis'] is None else f'{m["seconds_to_diagnosis"]}s'} |"
        )
    cats = sorted({c for m in summary.values() for c in m["by_category"]})
    cat_table = ""
    if cats:
        cat_table = "\n\n| agent | " + " | ".join(cats) + " |\n|---|" + "---|" * len(cats) + "\n"
        for agent, m in summary.items():
            cat_table += (
                f"| {agent} | " + " | ".join(_f(m["by_category"].get(c)) for c in cats) + " |\n"
            )
    return head + "\n".join(lines) + cat_table


def _mean(xs: list[Any], digits: int = 3) -> float | None:
    return round(mean(float(x) for x in xs), digits) if xs else None


def _f(x: float | None) -> str:
    return "-" if x is None else f"{x:.2f}"
