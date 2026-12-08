from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
BENCH_SMOKE = REPO / ".github" / "workflows" / "bench-smoke.yml"

EXPECTED_PATHS = [
    "apps/**",
    "agent/**",
    "bench/**",
    "deploy/helm/**",
    "deploy/k3d/**",
    ".github/workflows/bench-smoke.yml",
]


def _load_smoke() -> tuple[str, dict]:
    raw = BENCH_SMOKE.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)
    assert isinstance(data, dict)
    return raw, data


def test_bench_smoke_is_valid_yaml_with_expected_triggers_and_guards():
    _, wf = _load_smoke()
    assert wf["name"] == "bench-smoke"
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is True

    # PyYAML (YAML 1.1) parses an unquoted `on:` key as boolean True.
    triggers = wf.get("on", wf.get(True))
    assert isinstance(triggers, dict)

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["faults"]["default"] == "control-traffic-spike,redis-latency"
    assert inputs["mode"]["default"] == "read-only"

    # Pre-merge on pull_request + manual workflow_dispatch only; no duplicate post-merge push run.
    assert "push" not in triggers
    assert triggers["pull_request"]["paths"] == EXPECTED_PATHS


def test_bench_smoke_never_allows_cloud_and_uses_replay_mode():
    raw, wf = _load_smoke()
    assert "--allow-cloud" not in raw

    jobs = wf["jobs"]
    assert list(jobs.keys()) == ["smoke"]
    smoke = jobs["smoke"]
    assert smoke["runs-on"] == "ubuntu-24.04"
    # Bounded, so a hung cluster cannot hold a runner for the default six hours.
    assert 30 <= smoke["timeout-minutes"] <= 90

    run_cmds = [step["run"] for step in smoke["steps"] if "run" in step]
    assert any("--agent oracle" in cmd for cmd in run_cmds)
    assert any("--agent null" in cmd for cmd in run_cmds)
    assert any("--agent watchstander" in cmd and "--replay replay" in cmd for cmd in run_cmds)


def test_bench_smoke_always_uploads_artifacts_and_tears_down_cluster():
    _, wf = _load_smoke()
    steps = wf["jobs"]["smoke"]["steps"]

    upload_steps = [s for s in steps if s.get("uses") == "actions/upload-artifact@v4"]
    assert len(upload_steps) == 1
    assert upload_steps[0].get("if") == "always()"
    assert "runs/smoke-*" in str(upload_steps[0]["with"]["path"])

    teardown_steps = [s for s in steps if "deploy/k3d/down.sh" in s.get("run", "")]
    assert len(teardown_steps) == 1
    assert teardown_steps[0].get("if") == "always()"
