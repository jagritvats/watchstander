import json

from test_runner import FAST, FAULTS, env_for
from typer.testing import CliRunner
from watchbench.adapters import NullAgent, OracleAgent
from watchbench.cli import app
from watchbench.runner import run_fault
from watchbench.summary import load_runs, summarise, to_markdown


def test_summary_over_oracle_and_null_runs(tmp_path):
    for agent in (OracleAgent(), NullAgent()):
        d = tmp_path / agent.name
        d.mkdir()
        with (d / "results.jsonl").open("w") as fh:
            for fid in ("kafka-poison-dlq", "stale-dlq-after-ledger-fix", "control-traffic-spike"):
                spec = FAULTS[fid]
                fh.write(
                    json.dumps(run_fault(spec, agent, env_for(spec), timing=FAST).as_dict()) + "\n"
                )
    s = summarise(load_runs([tmp_path / "oracle", tmp_path / "null"]))
    assert s["oracle"]["overall"] == 1.0 and s["oracle"]["stale_uptake_rate"] == 0.0
    assert s["null"]["full_diagnosis_accuracy"] == 0.0 and s["null"]["invalid"] == 0
    assert set(s["oracle"]["by_category"]) == {"kafka", "staleness", "control"}
    md = to_markdown(s)
    assert "| oracle | 3 (0) | 1.00 |" in md and "staleness" in md

    out_dir = tmp_path / "bundle"
    res = CliRunner().invoke(
        app,
        ["summary", str(tmp_path / "oracle"), str(tmp_path / "null"), "--report-dir", str(out_dir)],
    )
    assert res.exit_code == 0, res.output
    assert (out_dir / "report.md").exists() and (out_dir / "pareto.svg").exists()


def test_holmesgpt_cli_requires_allow_cloud():
    res = CliRunner().invoke(app, ["run", "--agent", "holmesgpt", "--faults", "redis-latency"])
    assert res.exit_code != 0
    assert "allow-cloud" in res.output


def test_site_and_judge_cli_commands(tmp_path):
    d = tmp_path / "oracle"
    d.mkdir()
    spec = FAULTS["redis-latency"]
    (d / "results.jsonl").write_text(
        json.dumps(run_fault(spec, OracleAgent(), env_for(spec), timing=FAST).as_dict()) + "\n",
        encoding="utf-8",
    )
    site_dir = tmp_path / "site"
    res = CliRunner().invoke(app, ["site", str(d), "--out", str(site_dir), "--hide-truth"])
    assert res.exit_code == 0, res.output
    assert (site_dir / "index.html").exists()
    assert (site_dir / "pareto.svg").exists()
    assert (site_dir / "data.json").exists()

    # Judge is toggled off by default; refuses without --enable-judge and without --allow-cloud.
    off = CliRunner().invoke(app, ["judge", str(d)])
    assert off.exit_code != 0 and "toggled off" in off.output
    no_cloud = CliRunner().invoke(app, ["judge", str(d), "--enable-judge"])
    assert no_cloud.exit_code != 0 and "allow-cloud" in no_cloud.output
