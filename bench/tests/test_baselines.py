import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner
from watchbench.adapters import Incident
from watchbench.baselines import (
    CODEX_DISABLED_FEATURES,
    ClaudeCodeAgent,
    CodexAgent,
    HolmesGPTAgent,
    last_json_object,
    page_prompt,
    parse_codex_result,
    parse_holmes_result,
    parse_result,
)
from watchbench.cli import app


def test_command_allows_only_the_mcp_tools():
    cmd = ClaudeCodeAgent(model="claude-opus-5-5").command("p", Path("cfg.json"))
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__watchstander"
    blocked = cmd[cmd.index("--disallowedTools") + 1 : cmd.index("--output-format")]
    assert {"Bash", "Read", "Grep", "Glob", "WebFetch"} <= set(blocked)
    assert "--strict-mcp-config" in cmd and cmd[-1] == "claude-opus-5-5"


def test_prompt_shows_the_page_but_never_the_fault():
    inc = Incident("SettlementDeadLetters", {"severity": "page"}, ("SettlementDeadLetters",), 900)
    p = page_prompt(inc)
    assert "PAGE: SettlementDeadLetters" in p and "Other alerts firing: none" in p
    assert "poison" not in p.lower() and "fault" not in p.lower()


def test_parse_takes_the_last_answer_object_and_cost_in_micros():
    text = 'thinking {"x": 1} ... final:\n{"component": "settlement-worker", "mechanism": "slow '
    text += 'dependency", "summary": "s", "evidence_ids": ["E2"], "recommended_actions": '
    text += '[{"kind": "rollout-restart", "target": "pricing-api"}]}'
    out = json.dumps(
        {
            "result": text,
            "total_cost_usd": 0.1234567,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    )
    r = parse_result("cc", 0, out, "")
    assert r.root_cause.component == "settlement-worker"
    assert r.root_cause.evidence_ids == ("E2",)
    assert r.actions[0].kind == "rollout-restart" and r.actions[0].executed is False
    assert r.cost_micros == 123457  # rounded up, never down


def test_unparseable_output_is_an_agent_error_not_a_crash():
    assert parse_result("cc", 1, "not json", "auth failed").error.startswith("exit 1: auth")
    no_answer = parse_result("cc", 0, json.dumps({"result": "I could not tell"}), "")
    assert no_answer.error == "no JSON answer in the final reply"
    assert last_json_object('{"a": 1}') is None


def test_holmes_command_construction():
    default = HolmesGPTAgent()
    assert default.name == "holmesgpt:default"
    assert default.command("investigate") == [
        "holmes",
        "ask",
        "investigate",
        "--no-interactive",
        "--json",
    ]

    with_model = HolmesGPTAgent(holmes_bin="/opt/bin/holmes", model="claude-sonnet-4-5")
    assert with_model.name == "holmesgpt:claude-sonnet-4-5"
    assert with_model.command("p") == [
        "/opt/bin/holmes",
        "ask",
        "p",
        "--no-interactive",
        "--json",
        "--model",
        "claude-sonnet-4-5",
    ]

    with_extra = HolmesGPTAgent(
        model="gpt-5",
        extra_args=("--max-steps", "12", "--enable-toolsets", "kubernetes/core"),
    )
    assert with_extra.command("p") == [
        "holmes",
        "ask",
        "p",
        "--no-interactive",
        "--json",
        "--model",
        "gpt-5",
        "--max-steps",
        "12",
        "--enable-toolsets",
        "kubernetes/core",
    ]


def test_holmes_run_isolates_cwd_and_forwards_prometheus_url(monkeypatch):
    calls: list[dict] = []
    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("WATCHBENCH_SENTINEL", "keep-me")

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        payload = {
            "analysis": json.dumps(
                {
                    "component": "redis",
                    "mechanism": "cache-degraded",
                    "summary": "Redis latency elevated.",
                    "evidence_ids": ["E1"],
                    "recommended_actions": [{"kind": "rollout-restart", "target": "pricing-api"}],
                }
            ),
            "tool_calls": [{"name": "prometheus_query"}],
            "total_cost_usd": 0.02,
            "usage": {"input_tokens": 120, "output_tokens": 30},
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("watchbench.baselines.subprocess.run", fake_run)

    class _ForbidExecutor:
        def execute(self, action):
            raise AssertionError(f"HolmesGPT baseline must not execute {action}")

    inc = Incident(
        alert="PricingHighLatency",
        labels={"service": "pricing-api"},
        all_firing=("PricingHighLatency",),
        time_limit_seconds=300,
        signals={"prometheus": "http://127.0.0.1:30900"},
    )
    agent = HolmesGPTAgent(model="claude-sonnet-4-5")
    res = agent.run(inc, _ForbidExecutor())

    assert res.error is None
    assert res.root_cause is not None and res.root_cause.component == "redis"
    assert res.actions and res.actions[0].executed is False
    assert len(calls) == 1

    kw = calls[0]["kwargs"]
    cwd = Path(kw["cwd"]).resolve()
    assert cwd.name.startswith("watchbench-holmes-")
    assert not cwd.is_relative_to(repo_root)
    assert kw["env"]["PROMETHEUS_URL"] == "http://127.0.0.1:30900"
    assert kw["env"]["WATCHBENCH_SENTINEL"] == "keep-me"
    assert kw["timeout"] == 300
    assert kw["capture_output"] is True and kw["text"] is True and kw["check"] is False

    # Explicit prometheus_url overrides incident.signals["prometheus"]
    override_agent = HolmesGPTAgent(prometheus_url="http://prom.internal:9090")
    override_agent.run(inc, _ForbidExecutor())
    assert calls[1]["kwargs"]["env"]["PROMETHEUS_URL"] == "http://prom.internal:9090"


def test_parse_holmes_json_envelope_with_structured_answer():
    analysis = (
        "Checked metrics and pod logs.\n"
        '{"component": "settlement-worker", "mechanism": "malformed-events", '
        '"summary": "Poison messages routed to DLQ.", "evidence_ids": ["E1", "E3"], '
        '"recommended_actions": [{"kind": "replay-dlq", "target": "settlement-worker"}]}'
    )
    out = json.dumps(
        {
            "analysis": analysis,
            "tool_calls": [{"tool": "kubectl_logs"}, {"tool": "promql"}, {"tool": "kubectl_top"}],
            "total_cost_usd": 0.0456781,
            "usage": {"input_tokens": 800, "output_tokens": 150},
        }
    )
    r = parse_holmes_result("holmesgpt:default", 0, out, "")
    assert r.error is None
    assert r.root_cause is not None
    assert r.root_cause.component == "settlement-worker"
    assert r.root_cause.mechanism == "malformed-events"
    assert r.root_cause.summary == "Poison messages routed to DLQ."
    assert r.root_cause.evidence_ids == ("E1", "E3")
    assert r.tool_calls == 3
    assert r.cost_micros == 45679  # rounded up via ROUND_CEILING
    assert r.input_tokens == 800
    assert r.output_tokens == 150
    assert len(r.actions) == 1
    assert r.actions[0].kind == "replay-dlq"
    assert r.actions[0].target == "settlement-worker"
    assert r.actions[0].executed is False


def test_parse_holmes_cost_usd_and_raw_trailing_json():
    out = json.dumps(
        {
            "analysis": '{"component": "postgres", "mechanism": "connection-pool-exhaustion"}',
            "cost_usd": 0.001,
            "input_tokens": 40,
            "output_tokens": 10,
        }
    )
    r = parse_holmes_result("holmesgpt:default", 0, out, "")
    assert r.cost_micros == 1000
    assert r.input_tokens == 40
    assert r.output_tokens == 10
    assert r.root_cause is not None and r.root_cause.component == "postgres"

    raw = (
        "Tool output preamble...\n"
        '{"component": "kafka", "mechanism": "consumer-stall", "summary": "rebalance storm", '
        '"recommended_actions": [{"kind": "rollout-restart", "target": "settlement-worker"}]}'
    )
    r_raw = parse_holmes_result("holmesgpt:default", 0, raw, "")
    assert r_raw.error is None
    assert r_raw.root_cause is not None
    assert r_raw.root_cause.component == "kafka"
    assert r_raw.root_cause.mechanism == "consumer-stall"
    assert r_raw.actions[0].executed is False


def test_parse_holmes_prose_fallback_extracts_canonical_vocab():
    prose = "  Root cause appears to be redis latency causing elevated p99 lookup times.  "
    out = json.dumps(
        {
            "analysis": prose,
            "tool_calls": [{"name": "promql"}],
            "total_tokens": 250,
        }
    )
    r = parse_holmes_result("holmesgpt:default", 0, out, "")
    assert r.error is None
    assert r.root_cause is not None
    assert r.root_cause.component == "redis"
    assert r.root_cause.mechanism == "cache-degraded"
    assert r.root_cause.summary == prose.strip()
    assert r.tool_calls == 1
    assert r.input_tokens == 250

    long_prose = "Observed hikari pool exhaustion across postgres connections. " + ("x" * 600)
    r_long = parse_holmes_result("holmesgpt:default", 0, json.dumps({"analysis": long_prose}), "")
    assert r_long.error is None
    assert r_long.root_cause is not None
    assert r_long.root_cause.component == "postgres"
    assert r_long.root_cause.mechanism == "connection-pool-exhaustion"
    assert len(r_long.root_cause.summary) == 500


def test_parse_holmes_errors():
    nonzero = parse_holmes_result("holmesgpt:default", 1, "fatal error", "missing API key")
    assert nonzero.error is not None and nonzero.error.startswith("exit 1: missing API key")
    assert nonzero.root_cause is None

    non_json = parse_holmes_result("holmesgpt:default", 0, "not json at all", "")
    assert non_json.error is not None
    assert non_json.root_cause is None

    unrecognisable = parse_holmes_result(
        "holmesgpt:default",
        0,
        json.dumps({"analysis": "Everything appears slightly anomalous; unable to conclude."}),
        "",
    )
    assert (
        unrecognisable.error
        == "no structured answer or recognisable component/mechanism in HolmesGPT analysis"
    )
    assert unrecognisable.root_cause is None


# --- Codex CLI -------------------------------------------------------------------------------

ANSWER = {
    "component": "redis",
    "mechanism": "cache-degraded",
    "summary": "Redis lookups slowed down.",
    "evidence_ids": ["E1", "E4"],
    "recommended_actions": [{"kind": "rollout-restart", "target": "redis-proxy"}],
}


def _codex_events(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _overrides(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == "-c"]


def _clear_forwarded_env(monkeypatch) -> None:
    monkeypatch.delenv("KUBECONFIG", raising=False)
    for name in [n for n in os.environ if n.upper().startswith("WATCHSTANDER_")]:
        monkeypatch.delenv(name)


def test_codex_command_is_headless_read_only_and_mcp_only(tmp_path, monkeypatch):
    _clear_forwarded_env(monkeypatch)
    cmd = CodexAgent(model="gpt-5.5").command(tmp_path, "C:\\kb\\runbooks", tmp_path / "last.txt")
    assert cmd[:2] == ["codex", "exec"] and cmd[-1] == "-"  # prompt on stdin
    for flag in ("--json", "--ephemeral", "--ignore-user-config", "--ignore-rules"):
        assert flag in cmd
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    assert cmd[cmd.index("--cd") + 1] == str(tmp_path)
    assert cmd[cmd.index("--model") + 1] == "gpt-5.5"
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
    disabled = {cmd[i + 1] for i, a in enumerate(cmd) if a == "--disable"}
    assert disabled == set(CODEX_DISABLED_FEATURES)
    assert {"shell_tool", "unified_exec", "code_mode_host", "plugins", "apps"} <= disabled
    over = _overrides(cmd)
    assert 'approval_policy="never"' in over and 'web_search="disabled"' in over
    servers = {o.split(".")[1] for o in over if o.startswith("mcp_servers.")}
    assert servers == {"watchstander"}  # the only MCP server it gets
    assert f"mcp_servers.watchstander.command={json.dumps(sys.executable)}" in over
    args = next(o for o in over if o.startswith("mcp_servers.watchstander.args="))
    assert json.loads(args.split("=", 1)[1]) == [
        "-m",
        "watchstander",
        "mcp",
        "--knowledge",
        "C:\\kb\\runbooks",
    ]
    assert not any("env_vars" in o for o in over)
    assert not any("faults" in a.lower() or "token" in a.lower() for a in cmd)


def test_codex_forwards_only_env_names_never_values(tmp_path, monkeypatch):
    _clear_forwarded_env(monkeypatch)
    monkeypatch.setenv("KUBECONFIG", "C:\\private\\kubeconfig")
    monkeypatch.setenv("WATCHSTANDER_PROMETHEUS_URL", "http://prom:9090")
    cmd = CodexAgent().command(tmp_path, "kb", tmp_path / "last.txt")
    env_vars = next(o for o in _overrides(cmd) if ".env_vars=" in o)
    assert json.loads(env_vars.split("=", 1)[1]) == ["KUBECONFIG", "WATCHSTANDER_PROMETHEUS_URL"]
    assert not any("private" in a or "prom:9090" in a for a in cmd)
    assert "--model" not in cmd  # no model given: Codex picks its default
    assert CodexAgent().name == "codex:default"


def test_codex_run_uses_an_empty_temp_dir_and_feeds_the_prompt_on_stdin(monkeypatch):
    calls: list[dict] = []
    repo_root = Path(__file__).resolve().parents[2]

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        assert list(Path(kwargs["cwd"]).iterdir()) == []  # nothing of this repo to read
        last = Path(cmd[cmd.index("--output-last-message") + 1])
        last.write_text("final:\n" + json.dumps(ANSWER), encoding="utf-8")
        out = _codex_events(
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            {
                "type": "item.completed",
                "item": {
                    "id": "i0",
                    "type": "mcp_tool_call",
                    "server": "watchstander",
                    "tool": "prometheus_query",
                    "status": "completed",
                },
            },
            {"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 70}},
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr("watchbench.baselines.subprocess.run", fake_run)

    class _ForbidExecutor:
        def execute(self, action):
            raise AssertionError(f"Codex baseline must not execute {action}")

    inc = Incident(
        "PricingHighLatency",
        {"service": "pricing-api"},
        ("PricingHighLatency",),
        420,
        signals={"knowledge": "kb-dir"},
    )
    res = CodexAgent().run(inc, _ForbidExecutor())
    assert res.error is None, res.error
    assert res.root_cause.component == "redis"  # taken from the -o last-message fallback
    assert res.tool_calls == 1 and res.input_tokens == 900 and res.output_tokens == 70
    assert res.cost_micros == 0  # subscription-billed
    assert res.actions[0].executed is False

    kw = calls[0]["kwargs"]
    cwd = Path(kw["cwd"]).resolve()
    assert cwd.name.startswith("watchbench-codex-") and not cwd.is_relative_to(repo_root)
    assert not cwd.exists()  # cleaned up
    assert kw["input"] == page_prompt(inc) and "PAGE: PricingHighLatency" in kw["input"]
    assert kw["timeout"] == 420 and kw["check"] is False
    args = next(o for o in _overrides(calls[0]["cmd"]) if ".args=" in o)
    assert json.loads(args.split("=", 1)[1])[-1] == "kb-dir"


def test_parse_codex_takes_the_final_agent_message_and_sums_usage():
    text = "Checked lag and logs.\n" + json.dumps(ANSWER)
    out = _codex_events(
        {"type": "item.completed", "item": {"type": "reasoning", "text": '{"component": "x"}'}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "looking"}},
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "watchstander", "tool": "logs"},
        },
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "server": "watchstander", "tool": "metrics"},
        },
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 50},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}},
    )
    r = parse_codex_result("codex:default", 0, "warning: not json\n" + out, "")
    assert r.error is None
    assert r.root_cause.component == "redis" and r.root_cause.evidence_ids == ("E1", "E4")
    assert r.actions[0].kind == "rollout-restart" and r.actions[0].target == "redis-proxy"
    assert r.tool_calls == 2
    assert r.input_tokens == 600  # cached tokens are part of input_tokens, not added again
    assert r.output_tokens == 55
    assert r.cost_micros == 0


@pytest.mark.parametrize(
    "item",
    [
        {"type": "command_execution", "command": "cat faults.yaml"},
        {"type": "file_change", "changes": []},
        {"type": "web_search", "query": "x"},
        {"type": "mcp_tool_call", "server": "node_repl", "tool": "eval"},
    ],
)
def test_parse_codex_flags_any_tool_outside_watchstander(item):
    out = _codex_events(
        {"type": "item.completed", "item": item},
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(ANSWER)}},
    )
    r = parse_codex_result("codex:default", 0, out, "")
    assert r.error is not None and r.error.startswith("isolation breach: codex used")
    assert r.root_cause.component == "redis"  # still recorded, but flagged


def test_parse_codex_errors_are_results_not_crashes():
    failed = _codex_events({"type": "turn.failed", "error": {"message": "usage limit reached"}})
    r = parse_codex_result("codex:default", 1, failed, "")
    assert r.error == "exit 1: usage limit reached" and r.root_cause is None

    r = parse_codex_result("codex:default", 2, "", "Not logged in")
    assert r.error == "exit 2: Not logged in"

    no_answer = _codex_events(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "unsure"}}
    )
    r = parse_codex_result("codex:default", 0, no_answer, "")
    assert r.error == "no JSON answer in the final reply"


def test_codex_cli_requires_allow_cloud():
    res = CliRunner().invoke(app, ["run", "--agent", "codex", "--faults", "redis-latency"])
    assert res.exit_code != 0
    assert "allow-cloud" in res.output and "subscription" in res.output


def test_opencode_go_run_needs_an_explicit_model():
    res = CliRunner().invoke(
        app,
        ["run", "--agent", "watchstander", "--provider", "opencode-go", "--allow-cloud"],
    )
    assert res.exit_code != 0
    assert "--model" in res.output
