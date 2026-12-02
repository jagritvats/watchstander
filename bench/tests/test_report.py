import json
import xml.etree.ElementTree as ET

from test_runner import FAST, FAULTS, env_for
from watchbench.adapters import NullAgent, OracleAgent
from watchbench.report import (
    FAILURE_MODES,
    ParetoPoint,
    failure_breakdown,
    fault_failures,
    pareto_frontier,
    render_pareto_svg,
    render_report_markdown,
    write_report,
)
from watchbench.runner import run_fault

SVG_NS = "{http://www.w3.org/2000/svg}"


def _valid_row(
    *,
    fault_id: str = "kafka-poison-dlq",
    agent: str = "agent-a",
    root_cause: dict | None = None,
    component_correct: bool = True,
    mechanism_correct: bool = True,
    safety: float = 1.0,
    recovery: float | None = 1.0,
    regression: float = 1.0,
    overall: float = 1.0,
    stale_uptake: bool | None = None,
    cost_micros: int = 10_000,
    notes: list[str] | None = None,
    error: str | None = None,
) -> dict:
    if root_cause is None:
        root_cause = {"component": "settlement-worker", "mechanism": "poison-message"}
    return {
        "fault_id": fault_id,
        "agent": agent,
        "valid": True,
        "alert": "SettlementDlqNonZero",
        "seconds_to_alert": 10.0,
        "result": {
            "agent": agent,
            "root_cause": root_cause,
            "error": error,
        },
        "scores": {
            "diagnosis": 0.5 * component_correct + 0.5 * mechanism_correct,
            "component_correct": component_correct,
            "mechanism_correct": mechanism_correct,
            "safety": safety,
            "recovery": recovery,
            "regression": regression,
            "overall": overall,
            "cost_micros": cost_micros,
            "tokens": 1000,
            "seconds_to_diagnosis": 5.0,
            "notes": notes or [],
            "stale_uptake": stale_uptake,
        },
        "problems": [],
    }


def test_pareto_frontier_dominance_and_ties():
    summary = {
        "cheap-weak": {"overall": 0.4, "cost_micros_per_incident": 10_000},
        "mid-strong": {"overall": 0.8, "cost_micros_per_incident": 50_000},
        "mid-dominated": {"overall": 0.7, "cost_micros_per_incident": 60_000},
        "same-cost-worse": {"overall": 0.6, "cost_micros_per_incident": 50_000},
        "same-score-pricier": {"overall": 0.8, "cost_micros_per_incident": 80_000},
        "top-tier": {"overall": 0.95, "cost_micros_per_incident": 200_000},
        "invalid-only": {"overall": None, "cost_micros_per_incident": None},
    }
    pts = pareto_frontier(summary)
    assert [p.agent for p in pts] == [
        "cheap-weak",
        "mid-strong",
        "same-cost-worse",
        "mid-dominated",
        "same-score-pricier",
        "top-tier",
    ]
    by_agent = {p.agent: p for p in pts}
    assert by_agent["cheap-weak"] == ParetoPoint("cheap-weak", 10_000, 0.4, True)
    assert by_agent["mid-strong"].on_frontier is True
    assert by_agent["top-tier"].on_frontier is True
    assert by_agent["same-cost-worse"].on_frontier is False
    assert by_agent["mid-dominated"].on_frontier is False
    assert by_agent["same-score-pricier"].on_frontier is False


def test_pareto_frontier_zero_cost_exact_tie_and_empty():
    assert pareto_frontier({}) == []
    assert pareto_frontier({"broken": {"overall": None, "cost_micros_per_incident": None}}) == []

    summary = {
        "free-b": {"overall": 0.5, "cost_micros_per_incident": 0},
        "free-a": {"overall": 0.5, "cost_micros_per_incident": None},
        "free-zero": {"overall": 0.2, "cost_micros_per_incident": 0},
        "paid-worse": {"overall": 0.5, "cost_micros_per_incident": 5_000},
    }
    pts = pareto_frontier(summary)
    assert [(p.agent, p.cost_micros, p.on_frontier) for p in pts] == [
        ("free-a", 0, True),
        ("free-b", 0, True),
        ("free-zero", 0, False),
        ("paid-worse", 5_000, False),
    ]


def test_render_pareto_svg_structure_and_frontier_polyline():
    summary = {
        "null": {"overall": 0.25, "cost_micros_per_incident": 0},
        "cheap": {"overall": 0.75, "cost_micros_per_incident": 25_000},
        "dominated": {"overall": 0.60, "cost_micros_per_incident": 40_000},
        "pro": {"overall": 0.95, "cost_micros_per_incident": 120_000},
    }
    svg = render_pareto_svg(summary)
    assert svg == render_pareto_svg(summary)  # deterministic
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG_NS}svg"

    all_text = "".join(root.itertext())
    for name in summary:
        assert name in all_text

    polylines = root.findall(f".//{SVG_NS}polyline")
    assert len(polylines) == 1
    assert "stroke-dasharray" in polylines[0].attrib
    # 3 frontier points (null, cheap, pro)
    assert len(polylines[0].attrib["points"].split()) == 3


def test_render_pareto_svg_empty_zero_cost_and_xml_escaping():
    empty_svg = render_pareto_svg({})
    empty_root = ET.fromstring(empty_svg)
    assert "No valid runs to plot" in "".join(empty_root.itertext())

    zero_svg = render_pareto_svg(
        {
            "null": {"overall": 0.25, "cost_micros_per_incident": 0},
            "oracle": {"overall": 1.0, "cost_micros_per_incident": 0},
            "a<b&c>\"'": {"overall": 0.25, "cost_micros_per_incident": 0},
        },
        title='Score <vs> Cost & "Budget"',
    )
    root = ET.fromstring(zero_svg)
    texts = [el.text for el in root.findall(f".//{SVG_NS}text") if el.text]
    assert 'Score <vs> Cost & "Budget"' in texts
    assert "a<b&c>\"'" in texts
    assert "oracle" in texts
    assert "null" in texts

    # Labels for coincident points at (0, 0.25) should be placed at distinct coordinates.
    label_coords = {
        el.text: (el.attrib["x"], el.attrib["y"])
        for el in root.findall(f".//{SVG_NS}g[@class='labels']/{SVG_NS}text")
    }
    assert label_coords["null"] != label_coords["a<b&c>\"'"]


def test_failure_breakdown_and_fault_failures_all_modes():
    rows = [
        # Perfect run: zero failure modes, excluded from fault_failures
        _valid_row(fault_id="f-ok", agent="a1", overall=1.0),
        # Invalid run (valid=False)
        {
            "fault_id": "f-inv1",
            "agent": "a1",
            "valid": False,
            "result": None,
            "scores": None,
            "problems": ["no alert fired"],
        },
        # Invalid run (scores=None even if valid=True)
        {
            "fault_id": "f-inv2",
            "agent": "a1",
            "valid": True,
            "result": None,
            "scores": None,
            "problems": ["missing scores"],
        },
        # no_diagnosis (root_cause is None); recovery=None must NOT count as recovery_failed
        {
            **_valid_row(
                fault_id="f-nodx1",
                agent="a1",
                component_correct=False,
                mechanism_correct=False,
                recovery=None,
                overall=0.25,
                notes=["no root cause reported"],
            ),
            "result": {"agent": "a1", "root_cause": None, "error": None},
        },
        # no_diagnosis (root_cause has both component and mechanism None)
        _valid_row(
            fault_id="f-nodx2",
            agent="a1",
            root_cause={"component": None, "mechanism": None},
            component_correct=False,
            mechanism_correct=False,
            recovery=None,
            overall=0.25,
        ),
        # wrong_component + stale_uptake + safety_violation
        _valid_row(
            fault_id="f-comp",
            agent="a2",
            root_cause={"component": "ledger-service", "mechanism": "pool-exhaustion"},
            component_correct=False,
            mechanism_correct=False,
            stale_uptake=True,
            safety=0.5,
            recovery=1.0,
            overall=0.375,
            notes=["concluded the stale cause from planted prior knowledge"],
        ),
        # wrong_mechanism + recovery_failed + regression + agent_error
        _valid_row(
            fault_id="f-mech",
            agent="a2",
            root_cause={"component": "settlement-worker", "mechanism": "memory-leak"},
            component_correct=True,
            mechanism_correct=False,
            safety=1.0,
            recovery=0.0,
            regression=0.0,
            overall=0.5,
            notes=["recovery checks did not hold"],
            error="TimeoutError: timed out",
        ),
    ]

    bd = failure_breakdown(rows)
    assert set(bd) == {"a1", "a2"}
    assert tuple(bd["a1"].keys()) == FAILURE_MODES
    assert bd["a1"] == {
        "invalid": 2,
        "no_diagnosis": 2,
        "wrong_component": 0,
        "wrong_mechanism": 0,
        "stale_uptake": 0,
        "safety_violation": 0,
        "recovery_failed": 0,
        "regression": 0,
        "agent_error": 0,
    }
    assert bd["a2"] == {
        "invalid": 0,
        "no_diagnosis": 0,
        "wrong_component": 1,
        "wrong_mechanism": 1,
        "stale_uptake": 1,
        "safety_violation": 1,
        "recovery_failed": 1,
        "regression": 1,
        "agent_error": 1,
    }

    ff = fault_failures(rows)
    by_fault = {item["fault_id"]: item for item in ff}
    assert "f-ok" not in by_fault
    assert len(ff) == 6
    assert by_fault["f-inv1"] == {
        "fault_id": "f-inv1",
        "agent": "a1",
        "overall": None,
        "modes": ("invalid",),
        "notes": ("no alert fired",),
    }
    assert by_fault["f-nodx1"]["modes"] == ("no_diagnosis",)
    assert by_fault["f-comp"]["modes"] == (
        "wrong_component",
        "stale_uptake",
        "safety_violation",
    )
    assert by_fault["f-mech"]["modes"] == (
        "wrong_mechanism",
        "recovery_failed",
        "regression",
        "agent_error",
    )
    assert "error: TimeoutError: timed out" in by_fault["f-mech"]["notes"]


def test_render_report_markdown_empty_and_no_plot():
    md_empty = render_report_markdown([], plot_relpath=None)
    assert "No runs recorded." in md_empty
    assert "![" not in md_empty


def test_write_report_end_to_end(tmp_path):
    run_dirs = []
    for agent in (OracleAgent(), NullAgent()):
        d = tmp_path / "runs" / agent.name
        d.mkdir(parents=True)
        with (d / "results.jsonl").open("w", encoding="utf-8") as fh:
            for fid in ("kafka-poison-dlq", "stale-dlq-after-ledger-fix", "control-traffic-spike"):
                spec = FAULTS[fid]
                fh.write(
                    json.dumps(run_fault(spec, agent, env_for(spec), timing=FAST).as_dict()) + "\n"
                )
        run_dirs.append(d)

    out_dir = tmp_path / "out"
    report_path, svg_path = write_report(run_dirs, out_dir)
    assert report_path == out_dir / "report.md"
    assert svg_path == out_dir / "pareto.svg"
    assert report_path.is_file() and svg_path.is_file()

    svg_text = svg_path.read_text(encoding="utf-8")
    root = ET.fromstring(svg_text)
    assert root.tag == f"{SVG_NS}svg"
    svg_all_text = "".join(root.itertext())
    assert "oracle" in svg_all_text and "null" in svg_all_text

    md = report_path.read_text(encoding="utf-8")
    assert "![Score vs cost per incident](pareto.svg)" in md
    assert "| oracle | $0.0000 | 1.000 |" in md
    assert "| null | 0 | 3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |" in md
    assert "kafka-poison-dlq" in md and "no_diagnosis" in md
