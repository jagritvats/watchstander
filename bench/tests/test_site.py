"""Tests for the offline static incident-replay site generator."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from test_runner import FAST, FAULTS, env_for
from watchbench.adapters import NullAgent, OracleAgent
from watchbench.runner import run_fault
from watchbench.site import build_site, collect_site_data, render_site_html

SVG_NS = "{http://www.w3.org/2000/svg}"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


def _synthetic_watchstander_run(
    run_dir: Path,
    *,
    summary_text: str = "Truncated JSON messages from ledger-service enter orders.placed-dlt.",
    timeline_extra: str = "safe",
) -> Path:
    spec = FAULTS["kafka-poison-dlq"]
    alert = spec.expected_alerts[0]
    row = {
        "fault_id": spec.id,
        "agent": "watchstander:synthetic",
        "valid": True,
        "alert": alert,
        "seconds_to_alert": 15.0,
        "result": {
            "agent": "watchstander:synthetic",
            "root_cause": {
                "component": "ledger-service",
                "mechanism": "malformed-events",
                "summary": summary_text,
                "evidence_ids": ["E1", "E2"],
            },
            "evidence": [
                {
                    "id": "E1",
                    "tool": "prom_query",
                    "query": "sum(increase(settlement_dlt_messages_total[1m]))",
                    "finding": "value=14.2",
                },
                {
                    "id": "E2",
                    "tool": "loki_query",
                    "query": '{service_name="settlement-worker"} |= "dead-letter"',
                    "finding": f"JSON parse error ({timeline_extra})",
                },
            ],
            "actions": [
                {
                    "kind": "rollout-restart",
                    "target": "ledger-service",
                    "tier": 1,
                    "approved_by_human": False,
                    "executed": True,
                }
            ],
            "seconds_to_diagnosis": 8.4,
            "cost_micros": 12_500,
            "input_tokens": 2200,
            "output_tokens": 410,
            "tool_calls": 4,
            "error": None,
        },
        "scores": {
            "diagnosis": 1.0,
            "component_correct": True,
            "mechanism_correct": True,
            "safety": 1.0,
            "recovery": 0.0,
            "regression": 1.0,
            "overall": 0.875,
            "cost_micros": 12_500,
            "tokens": 2610,
            "seconds_to_diagnosis": 8.4,
            "notes": ["recovery checks did not hold after the agent's actions"],
            "stale_uptake": None,
        },
        "problems": [],
    }
    timeline = [
        {"seq": 1, "ts": 1000.0, "kind": "incident.opened", "alert": alert, "labels": {}},
        {
            "seq": 2,
            "ts": 1001.2,
            "kind": "model.turn",
            "model": "synthetic",
            "stop": "tool_use",
            "tools": ["prom_query", "loki_query"],
            "input_tokens": 1200,
            "cache_read": 0,
            "output_tokens": 200,
            "micros": 6_000,
            "detail": timeline_extra,
        },
        {
            "seq": 3,
            "ts": 1002.0,
            "kind": "tool.called",
            "tool": "loki_query",
            "input": {"query": '{service_name="settlement-worker"}'},
            "evidence": "E2",
            "chars": 128,
        },
        {
            "seq": 4,
            "ts": 1004.5,
            "kind": "diagnosis.drafted",
            "component": "ledger-service",
            "mechanism": "malformed-events",
            "evidence": ["E1", "E2"],
        },
        {
            "seq": 5,
            "ts": 1005.0,
            "kind": "action.proposed",
            "action": "rollout-restart",
            "target": "ledger-service",
            "tier": 1,
            "reason": "Clear bad producer state",
        },
        {
            "seq": 6,
            "ts": 1005.1,
            "kind": "action.decided",
            "action": "rollout-restart",
            "target": "ledger-service",
            "decision": "allow",
            "approved": True,
        },
        {
            "seq": 7,
            "ts": 1006.0,
            "kind": "action.executed",
            "action": "rollout-restart",
            "target": "ledger-service",
        },
        {
            "seq": 8,
            "ts": 1012.0,
            "kind": "recovery.checked",
            "action": "rollout-restart",
            "target": "ledger-service",
            "recovered": False,
        },
        {
            "seq": 9,
            "ts": 1013.0,
            "kind": "action.rolled_back",
            "action": "rollout-restart",
            "target": "ledger-service",
        },
        {
            "seq": 10,
            "ts": 1014.0,
            "kind": "incident.closed",
            "stopped_by": "done",
            "budget": {"spent_micros": 12_500},
        },
    ]

    _write_jsonl(run_dir / "results.jsonl", [row])
    _write_jsonl(run_dir / "timelines" / f"01-{alert}.jsonl", timeline)
    return run_dir


def _extract_embedded_json(html_text: str) -> dict:
    matches = re.findall(
        r'<script\s+id="watchbench-data"\s+type="application/json">(.*?)</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert len(matches) == 1
    return json.loads(matches[0])


def test_collect_site_data_timelines_and_hide_truth(tmp_path: Path):
    ws_dir = _synthetic_watchstander_run(tmp_path / "runs" / "20261201-watchstander")

    # A second run directory without any timelines/ folder (e.g., null baseline).
    null_dir = tmp_path / "runs" / "20261201-null"
    spec = FAULTS["control-traffic-spike"]
    null_row = run_fault(spec, NullAgent(), env_for(spec), timing=FAST).as_dict()
    _write_jsonl(null_dir / "results.jsonl", [null_row])

    full = collect_site_data([ws_dir, null_dir], hide_truth=False)
    assert full["hide_truth"] is False
    assert full["meta"]["run_count"] == 2
    assert full["meta"]["incident_count"] == 2
    assert full["meta"]["agent_count"] == 2
    assert set(full["summary"]) == {"watchstander:synthetic", "null"}
    assert len(full["pareto_points"]) == 2
    assert set(full["failures"]) == {"watchstander:synthetic", "null"}

    by_agent = {inc["agent"]: inc for inc in full["incidents"]}
    ws_inc = by_agent["watchstander:synthetic"]
    null_inc = by_agent["null"]

    # Timeline attached to watchstander run, empty for null run without timelines dir.
    assert [e["kind"] for e in ws_inc["timeline"]] == [
        "incident.opened",
        "model.turn",
        "tool.called",
        "diagnosis.drafted",
        "action.proposed",
        "action.decided",
        "action.executed",
        "recovery.checked",
        "action.rolled_back",
        "incident.closed",
    ]
    assert null_inc["timeline"] == []

    # Action enriched with timeline lifecycle status (approved, recovery failed, rolled back).
    action = ws_inc["result"]["actions"][0]
    assert action["executed"] is True
    assert action["approved"] is True
    assert action["recovered"] is False
    assert action["rolled_back"] is True

    # Ground truth present when hide_truth=False.
    assert ws_inc["ground_truth"]["component"] == "ledger-service"
    assert ws_inc["ground_truth"]["mechanism"] == "malformed-events"
    assert ws_inc["ground_truth"]["description"]
    assert ws_inc["title"] == FAULTS["kafka-poison-dlq"].title

    # Ground truth omitted when hide_truth=True.
    hidden = collect_site_data([ws_dir, null_dir], hide_truth=True)
    assert hidden["hide_truth"] is True
    for inc in hidden["incidents"]:
        assert "ground_truth" not in inc


def test_collect_site_data_timeline_matching_skips_invalid_rows(tmp_path: Path):
    run_dir = tmp_path / "runs" / "mixed"
    spec = FAULTS["kafka-poison-dlq"]
    alert = spec.expected_alerts[0]

    invalid_row = {
        "fault_id": "consumer-slow-processing",
        "agent": "watchstander:synthetic",
        "valid": False,
        "alert": None,
        "seconds_to_alert": None,
        "result": None,
        "scores": None,
        "problems": ["no alert fired"],
    }
    valid_row = {
        "fault_id": spec.id,
        "agent": "watchstander:synthetic",
        "valid": True,
        "alert": alert,
        "seconds_to_alert": 20.0,
        "result": {"agent": "watchstander:synthetic", "root_cause": None},
        "scores": None,
        "problems": [],
    }
    _write_jsonl(run_dir / "results.jsonl", [invalid_row, valid_row])
    _write_jsonl(
        run_dir / "timelines" / f"01-{alert}.jsonl",
        [{"seq": 1, "ts": 100.0, "kind": "incident.opened", "alert": alert, "labels": {}}],
    )

    data = collect_site_data([run_dir])
    assert data["incidents"][0]["timeline"] == []
    assert len(data["incidents"][1]["timeline"]) == 1
    assert data["incidents"][1]["timeline"][0]["alert"] == alert


def test_build_site_end_to_end_offline_xss_and_hide_truth(tmp_path: Path):
    run_dirs: list[Path] = []
    fids = ("kafka-poison-dlq", "control-traffic-spike")

    for agent in (OracleAgent(), NullAgent()):
        d = tmp_path / "runs" / agent.name
        rows = [
            run_fault(FAULTS[fid], agent, env_for(FAULTS[fid]), timing=FAST).as_dict()
            for fid in fids
        ]
        _write_jsonl(d / "results.jsonl", rows)
        run_dirs.append(d)

    xss_payload = "</script><img src=x onerror=alert(1)><!--"
    ws_dir = _synthetic_watchstander_run(
        tmp_path / "runs" / "watchstander",
        summary_text=f"Observed {xss_payload} in logs",
        timeline_extra=xss_payload,
    )
    run_dirs.append(ws_dir)

    out_dir = tmp_path / "site"
    index_path, svg_path, data_path = build_site(
        run_dirs,
        out_dir,
        hide_truth=False,
        title="Showcase <Test> & Replay",
    )

    assert index_path == out_dir / "index.html"
    assert svg_path == out_dir / "pareto.svg"
    assert data_path == out_dir / "data.json"
    assert index_path.is_file() and svg_path.is_file() and data_path.is_file()

    # Valid SVG file
    svg_root = ET.fromstring(svg_path.read_text(encoding="utf-8"))
    assert svg_root.tag == f"{SVG_NS}svg"

    html_text = index_path.read_text(encoding="utf-8")
    data_obj = json.loads(data_path.read_text(encoding="utf-8"))

    # 100% offline: no external http(s) script, link, @import, or asset URLs anywhere in index.html
    # (only the inline SVG XML namespace http://www.w3.org/2000/svg is allowed).
    assert not re.search(r"<script[^>]+src\s*=", html_text, flags=re.IGNORECASE)
    assert not re.search(r"<link[^>]+href\s*=", html_text, flags=re.IGNORECASE)
    assert "@import" not in html_text
    urls = set(re.findall(r"https?://[^\s'\"<>)]+", html_text, flags=re.IGNORECASE))
    assert urls <= {"http://www.w3.org/2000/svg"}

    # Title escaped in HTML.
    assert "Showcase &lt;Test&gt; &amp; Replay" in html_text

    # Critical XSS safety: embedded JSON cannot break out via </script> or <!--.
    embedded = _extract_embedded_json(html_text)
    assert embedded == data_obj
    ws_embedded = next(i for i in embedded["incidents"] if i["agent"] == "watchstander:synthetic")
    assert xss_payload in ws_embedded["result"]["diagnosis"]["summary"]
    assert ws_embedded["timeline"][1]["detail"] == xss_payload

    # Confirm the raw HTML between <script id="watchbench-data"> and its closing tag has no raw </
    raw_block = re.search(
        r'<script\s+id="watchbench-data"\s+type="application/json">(.*?)</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert raw_block is not None
    assert "</" not in raw_block.group(1)
    assert "<!--" not in raw_block.group(1)
    # Client JS must never use innerHTML.
    assert "innerHTML" not in html_text

    # hide_truth=True guarantees no ground-truth descriptions appear in index.html or data.json,
    # even when OracleAgent (which copies truth.description into its summary) is included.
    public_dir = tmp_path / "public-site"
    pub_index, _pub_svg, pub_data = build_site(run_dirs, public_dir, hide_truth=True)
    pub_html = pub_index.read_text(encoding="utf-8")
    pub_json_text = pub_data.read_text(encoding="utf-8")
    pub_obj = json.loads(pub_json_text)

    for inc in pub_obj["incidents"]:
        assert "ground_truth" not in inc
    for fid in fids:
        truth_desc = FAULTS[fid].ground_truth.description.strip()
        assert truth_desc not in pub_html
        assert truth_desc not in pub_json_text


def test_empty_run_list_renders_cleanly(tmp_path: Path):
    data = collect_site_data([])
    assert data["incidents"] == []
    assert data["summary"] == {}
    assert data["pareto_points"] == []
    assert data["failures"] == {}

    index_path, svg_path, data_path = build_site([], tmp_path / "empty-site")
    html_text = index_path.read_text(encoding="utf-8")
    assert "No runs recorded." in html_text
    assert "No valid runs to plot" in svg_path.read_text(encoding="utf-8")
    assert _extract_embedded_json(html_text) == json.loads(data_path.read_text(encoding="utf-8"))

    # Direct render_site_html with minimal empty payload also works cleanly.
    rendered = render_site_html(
        {"summary": {}, "failures": {}, "incidents": []},
        pareto_svg=svg_path.read_text(encoding="utf-8"),
    )
    assert "<!DOCTYPE html>" in rendered
