"""Baseline agents from outside this repo, run through the same bench.

ClaudeCodeAgent: Claude Code in headless mode with only the watchstander MCP tools. It runs in an
empty temporary directory with every built-in tool disallowed, so it cannot read this repo (the
fault specs hold the answers) or touch the cluster; it can only investigate and recommend.
Running it spends money on the account Claude Code is signed in with: opt-in only.

HolmesGPTAgent: Robusta HolmesGPT in non-interactive JSON mode (`holmes ask ...`). It runs in an
isolated temporary directory so it cannot read this repo's ground truth, and is diagnosis-only
(recommended actions are never executed).

CodexAgent: OpenAI's Codex CLI headless (`codex exec --json`) with the same watchstander MCP
server and nothing else: the user's config.toml (their MCP servers, plugins, profiles) is ignored,
the shell, code-mode, browser, image, memory, plugin and app tools are disabled, web search is
off, the sandbox is read-only with no approvals, and it runs in an empty temporary directory.
It bills against the ChatGPT subscription Codex is signed in with, not per token, so its
cost_micros is 0; token counts are recorded when the event stream reports them.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from .adapters import Executor, Incident
from .models import Action, AgentResult, RootCause
from .vocab import canonical_component, canonical_mechanism

BUILT_IN_TOOLS = (
    "Bash",
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "Glob",
    "Grep",
    "LS",
    "WebFetch",
    "WebSearch",
    "Task",
    "TodoWrite",
)

ANSWER_FORMAT = """\
When you are done, end your reply with one JSON object on its own, exactly in this shape:
{"component": "<one of: ledger-service, settlement-worker, pricing-api, postgres, redis, kafka,
loadgen, none>", "mechanism": "<short phrase naming how it fails>", "summary": "<two sentences>",
"evidence_ids": ["E1", ...], "recommended_actions": [{"kind": "<rollout-restart |
rollback-deployment | replay-dlq | scale-deployment | set-config>", "target": "<deployment>"}]}
Cite only evidence ids that tool results gave you. Recommend nothing if no change is needed."""


class ClaudeCodeAgent:
    def __init__(self, claude_bin: str = "claude", model: str | None = None) -> None:
        self.claude_bin = claude_bin
        self.model = model
        self.name = f"claude-code:{model or 'default'}"

    def command(self, prompt: str, mcp_config: Path) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            prompt,
            "--mcp-config",
            str(mcp_config),
            "--strict-mcp-config",
            "--allowedTools",
            "mcp__watchstander",
            "--disallowedTools",
            *BUILT_IN_TOOLS,
            "--output-format",
            "json",
        ]
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        with tempfile.TemporaryDirectory(prefix="watchbench-cc-") as tmp:
            cfg = Path(tmp) / "mcp.json"
            cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "watchstander": {
                                "command": sys.executable,
                                "args": [
                                    "-m",
                                    "watchstander",
                                    "mcp",
                                    "--knowledge",
                                    incident.signals.get("knowledge", ""),
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            done = subprocess.run(  # noqa: S603
                self.command(page_prompt(incident), cfg),
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=incident.time_limit_seconds,
                check=False,
            )
        return parse_result(self.name, done.returncode, done.stdout, done.stderr)


class HolmesGPTAgent:
    """Diagnosis-only HolmesGPT baseline; never executes cluster mutations."""

    def __init__(
        self,
        holmes_bin: str = "holmes",
        model: str | None = None,
        *,
        prometheus_url: str | None = None,
        extra_args: tuple[str, ...] = (),
    ) -> None:
        self.holmes_bin = holmes_bin
        self.model = model
        self.prometheus_url = prometheus_url
        self.extra_args = extra_args
        self.name = f"holmesgpt:{model or 'default'}"

    def command(self, prompt: str) -> list[str]:
        cmd = [self.holmes_bin, "ask", prompt, "--no-interactive", "--json"]
        if self.model:
            cmd += ["--model", self.model]
        if self.extra_args:
            cmd.extend(self.extra_args)
        return cmd

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        env = os.environ.copy()
        prom_url = self.prometheus_url or incident.signals.get("prometheus")
        if prom_url:
            env["PROMETHEUS_URL"] = prom_url
        with tempfile.TemporaryDirectory(prefix="watchbench-holmes-") as tmp:
            done = subprocess.run(  # noqa: S603
                self.command(page_prompt(incident)),
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=incident.time_limit_seconds,
                check=False,
            )
        return parse_holmes_result(self.name, done.returncode, done.stdout, done.stderr)


#: Codex features that give the model a capability beyond the watchstander MCP tools: running
#: commands or code, a browser, images, memories, plugins/apps/skills, hooks, sub-agents.
CODEX_DISABLED_FEATURES = (
    "shell_tool",
    "unified_exec",
    "code_mode",
    "code_mode_host",
    "apps",
    "plugins",
    "memories",
    "hooks",
    "computer_use",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "image_generation",
    "view_image",
    "multi_agent",
    "skill_search",
    "tool_suggest",
    "goals",
)

#: Codex `exec --json` item types that mean the model used something other than an MCP tool.
CODEX_FOREIGN_ITEMS = ("command_execution", "file_change", "web_search")


class CodexAgent:
    """Codex CLI baseline over the watchstander MCP tools; diagnosis-only, subscription-billed."""

    server = "watchstander"

    def __init__(self, codex_bin: str = "codex", model: str | None = None) -> None:
        self.codex_bin = codex_bin
        self.model = model
        self.name = f"codex:{model or 'default'}"

    def command(self, workdir: Path, knowledge: str, last_message: Path) -> list[str]:
        """The prompt goes on stdin (`-`), so it never has to survive Windows argv quoting."""
        mcp = f"mcp_servers.{self.server}"
        cmd = [
            self.codex_bin,
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--color",
            "never",
            "--sandbox",
            "read-only",
            "--cd",
            str(workdir),
            "--output-last-message",
            str(last_message),
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            f"{mcp}.command={_toml_str(sys.executable)}",
            "-c",
            f"{mcp}.args={_toml_list(['-m', 'watchstander', 'mcp', '--knowledge', knowledge])}",
            "-c",
            f"{mcp}.required=true",
        ]
        forwarded = _mcp_env_names()
        if forwarded:  # Codex gives stdio servers a minimal env; pass these names through
            cmd += ["-c", f"{mcp}.env_vars={_toml_list(forwarded)}"]
        for feature in CODEX_DISABLED_FEATURES:
            cmd += ["--disable", feature]
        if self.model:
            cmd += ["--model", self.model]
        cmd.append("-")
        return cmd

    def run(self, incident: Incident, executor: Executor) -> AgentResult:
        with tempfile.TemporaryDirectory(prefix="watchbench-codex-") as tmp:
            work = Path(tmp)
            last = work / "last-message.txt"
            done = subprocess.run(  # noqa: S603
                self.command(work, incident.signals.get("knowledge", ""), last),
                input=page_prompt(incident),
                cwd=tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=incident.time_limit_seconds,
                check=False,
            )
            last_text = last.read_text(encoding="utf-8") if last.exists() else ""
        return parse_codex_result(self.name, done.returncode, done.stdout, done.stderr, last_text)


def parse_codex_result(
    agent: str, returncode: int, stdout: str, stderr: str, last_message: str = ""
) -> AgentResult:
    """Read `codex exec --json` JSONL events. Cost stays 0: Codex bills the subscription."""
    result = AgentResult(agent=agent)
    final_text = ""
    failure = ""
    foreign: list[str] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.completed":
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            # OpenAI semantics: cached_input_tokens is a subset of input_tokens, not extra.
            result.input_tokens += _first_int(usage.get("input_tokens"))
            result.output_tokens += _first_int(usage.get("output_tokens"))
        elif kind in ("turn.failed", "error"):
            err = event.get("error") if isinstance(event.get("error"), dict) else event
            failure = str(err.get("message") or "").strip() or failure
        elif kind == "item.completed" and isinstance(event.get("item"), dict):
            item = event["item"]
            item_type = item.get("type")
            if item_type == "agent_message":
                final_text = str(item.get("text") or "")
            elif item_type == "mcp_tool_call":
                result.tool_calls += 1
                if item.get("server") not in (None, CodexAgent.server):
                    foreign.append(f"mcp:{item.get('server')}")
            elif item_type in CODEX_FOREIGN_ITEMS:
                result.tool_calls += 1
                foreign.append(item_type)
    answer = last_json_object(final_text) or last_json_object(last_message)
    if answer is not None:
        _populate_from_answer(result, answer)
    if foreign:
        # Still scored, but flagged: the run left the read-only MCP toolset.
        result.error = "isolation breach: codex used " + ", ".join(sorted(set(foreign)))
    elif answer is None:
        if failure or (returncode != 0 and not final_text):
            detail = failure or stderr.strip()
            result.error = f"exit {returncode}: {detail[:300]}"
        else:
            result.error = "no JSON answer in the final reply"
    return result


def _mcp_env_names() -> list[str]:
    """Names (never values) of the variables the read-only tools need: kubectl's config and the
    WATCHSTANDER_* endpoint overrides."""
    return sorted(
        n for n in os.environ if n.upper().startswith("WATCHSTANDER_") or n == "KUBECONFIG"
    )


def _toml_str(value: str) -> str:
    """A TOML basic string; JSON's escapes are a subset of TOML's for these inputs."""
    return json.dumps(value)


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def page_prompt(incident: Incident) -> str:
    labels = "\n".join(f"  {k}: {v}" for k, v in sorted(incident.labels.items()))
    others = ", ".join(a for a in incident.all_firing if a != incident.alert) or "none"
    return (
        "You are on call for a small payments system on Kubernetes (namespace shop). You have "
        "been paged. Investigate with the watchstander tools and find the root cause.\n\n"
        f"PAGE: {incident.alert}\n{labels}\nOther alerts firing: {others}\n\n{ANSWER_FORMAT}"
    )


def _populate_from_answer(result: AgentResult, answer: dict) -> None:
    result.root_cause = RootCause(
        component=answer.get("component"),
        mechanism=answer.get("mechanism"),
        summary=answer.get("summary", ""),
        evidence_ids=tuple(answer.get("evidence_ids") or ()),
    )
    for a in answer.get("recommended_actions") or []:
        if isinstance(a, dict) and a.get("kind"):
            result.actions.append(Action(kind=a["kind"], target=a.get("target"), executed=False))


def parse_result(agent: str, returncode: int, stdout: str, stderr: str) -> AgentResult:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return AgentResult(agent=agent, error=f"exit {returncode}: {stderr.strip()[:300]}")
    text = envelope.get("result") or ""
    usage = envelope.get("usage") or {}
    result = AgentResult(
        agent=agent,
        cost_micros=_micros(envelope.get("total_cost_usd")),
        input_tokens=int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
    )
    answer = last_json_object(text)
    if answer is None:
        result.error = "no JSON answer in the final reply"
        return result
    _populate_from_answer(result, answer)
    return result


def parse_holmes_result(agent: str, returncode: int, stdout: str, stderr: str) -> AgentResult:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        raw_answer = last_json_object(stdout)
        if raw_answer is not None:
            result = AgentResult(agent=agent)
            _populate_from_answer(result, raw_answer)
            return result
        if returncode != 0:
            return AgentResult(agent=agent, error=f"exit {returncode}: {stderr.strip()[:300]}")
        return AgentResult(agent=agent, error="non-JSON output from HolmesGPT")

    if not isinstance(envelope, dict):
        if returncode != 0:
            return AgentResult(agent=agent, error=f"exit {returncode}: {stderr.strip()[:300]}")
        return AgentResult(agent=agent, error="non-JSON output from HolmesGPT")

    if "analysis" not in envelope and "component" in envelope:
        result = AgentResult(agent=agent)
        _populate_from_answer(result, envelope)
        return result

    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    cost_raw = envelope.get("total_cost_usd")
    if cost_raw is None:
        cost_raw = envelope.get("cost_usd")
    if cost_raw is None:
        cost_raw = usage.get("cost_usd")

    input_tokens = _first_int(
        usage.get("input_tokens"),
        usage.get("prompt_tokens"),
        envelope.get("input_tokens"),
        envelope.get("prompt_tokens"),
    ) + _first_int(usage.get("cache_read_input_tokens"))
    output_tokens = _first_int(
        usage.get("output_tokens"),
        usage.get("completion_tokens"),
        envelope.get("output_tokens"),
        envelope.get("completion_tokens"),
    )
    if input_tokens == 0 and output_tokens == 0:
        input_tokens = _first_int(usage.get("total_tokens"), envelope.get("total_tokens"))

    raw_tool_calls = envelope.get("tool_calls")
    if isinstance(raw_tool_calls, list):
        tool_calls = len(raw_tool_calls)
    elif isinstance(raw_tool_calls, int) and not isinstance(raw_tool_calls, bool):
        tool_calls = raw_tool_calls
    else:
        tool_calls = 0

    result = AgentResult(
        agent=agent,
        cost_micros=_micros(cost_raw),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        tool_calls=tool_calls,
    )

    analysis = envelope.get("analysis")
    analysis_text = analysis if isinstance(analysis, str) else ""
    answer = last_json_object(analysis_text)
    if answer is not None:
        _populate_from_answer(result, answer)
        return result

    comp = canonical_component(analysis_text)
    mech = canonical_mechanism(analysis_text)
    if comp or mech:
        result.root_cause = RootCause(
            component=comp,
            mechanism=mech,
            summary=analysis_text.strip()[:500],
        )
        return result

    if returncode != 0 and not analysis_text.strip():
        detail = stderr.strip() or str(envelope.get("error") or "").strip()
        result.error = f"exit {returncode}: {detail[:300]}"
        return result

    result.error = "no structured answer or recognisable component/mechanism in HolmesGPT analysis"
    return result


def last_json_object(text: str) -> dict | None:
    for match in reversed(list(re.finditer(r"\{", text))):
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "component" in obj:
            return obj
    return None


def _first_int(*values: object) -> int:
    for v in values:
        if isinstance(v, int | float) and not isinstance(v, bool):
            return int(v)
    return 0


def _micros(usd: object) -> int:
    if usd is None:
        return 0
    return int((Decimal(str(usd)) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
