"""watchstander command line.

watchstander tools                                     list the agent's tools
watchstander investigate --alert OrderApiErrors \\
    --provider anthropic --model claude-opus-5-5 --allow-cloud --max-usd 1
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
from rich.console import Console

from .budget import Budget
from .events import EventLog
from .llm import build_model
from .loop import Investigator
from .money import fmt, usd
from .policy import MODES
from .tools import read_tools

app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console()


def _mode(value: str) -> str:
    if value not in MODES:
        raise typer.BadParameter(f"must be one of {', '.join(MODES)}")
    return value


@app.command()
def tools(knowledge: str = typer.Option("runbooks")) -> None:
    for t in read_tools(knowledge=knowledge):
        console.print(f"[bold]{t.name}[/bold]  {t.description}")


@app.command()
def investigate(
    alert: str = typer.Option(..., help="alert name, as the page shows it"),
    label: list[str] = typer.Option([], help="alert label k=v (repeatable)"),
    provider: str = typer.Option(
        "anthropic", help="anthropic | gemini | openai-compat | opencode-go"
    ),
    model: str = typer.Option("claude-opus-5-5"),
    base_url: str = typer.Option(None),
    effort: str = typer.Option("medium"),
    replay: str = typer.Option("auto", help="record | replay | auto"),
    cache: Path = typer.Option(Path("runs/turns.sqlite")),
    max_usd: str = typer.Option("1.00", help="hard spend cap for this investigation"),
    allow_cloud: bool = typer.Option(False, help="permit paid model calls"),
    events: Path = typer.Option(None, help="write the event timeline here (JSONL)"),
    knowledge: str = typer.Option("runbooks", help="runbook/incident dirs (os.pathsep-joined)"),
    namespace: str = typer.Option("shop", help="namespace the tools read"),
) -> None:
    labels = dict(kv.split("=", 1) for kv in label)
    chat = build_model(
        provider,
        model,
        replay=replay,
        cache=cache,
        base_url=base_url,
        effort=effort,
        allow_cloud=allow_cloud,  # type: ignore[arg-type]
    )
    inv = Investigator(
        chat,
        read_tools(knowledge=knowledge, namespace=namespace),
        budget=Budget(max_micros=usd(max_usd)),
        events=EventLog(events),
    )
    r = inv.run(alert, labels)
    d = r.diagnosis
    console.print_json(
        json.dumps(
            {
                "diagnosis": d.__dict__ if d else None,
                "proposals": [p.__dict__ for p in r.proposals],
                "cost": fmt(r.cost_micros),
                "turns": r.turns,
                "tool_calls": r.tool_calls,
                "stopped_by": r.stopped_by,
            },
            default=list,
        )
    )


@app.command()
def serve(
    provider: str = typer.Option(
        "anthropic", help="anthropic | gemini | openai-compat | opencode-go"
    ),
    model: str = typer.Option("claude-opus-5-5"),
    base_url: str = typer.Option(None),
    effort: str = typer.Option("medium"),
    mode: str = typer.Option(
        "approve-all", help="read-only | approve-all | auto-tier1", callback=_mode
    ),
    max_usd: str = typer.Option("1.00", help="spend cap per incident"),
    allow_cloud: bool = typer.Option(False, help="permit paid model calls"),
    cache: Path = typer.Option(Path("runs/turns.sqlite")),
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8090),
    knowledge: str = typer.Option("runbooks", help="runbook/incident dirs (os.pathsep-joined)"),
    namespace: str = typer.Option("shop", help="namespace the agent reads and acts in"),
    recovery_timeout: float = typer.Option(120, help="seconds to wait for the page to clear"),
    approval_token_env: str = typer.Option(
        "WATCHSTANDER_APPROVAL_TOKEN", help="env var holding the bearer token for approvals"
    ),
    allow_anonymous_approvals: bool = typer.Option(
        False, help="let anyone who reaches the port approve (local experiments only)"
    ),
) -> None:
    """Run the Alertmanager webhook and the approval page."""
    import uvicorn

    from .api import create_app

    token = os.environ.get(approval_token_env, "")
    if mode != "read-only" and not token and not allow_anonymous_approvals:
        raise typer.BadParameter(
            f"{mode} executes actions, so approvals need a token: set {approval_token_env}, "
            "or pass --allow-anonymous-approvals for a local experiment",
            param_hint="--mode",
        )

    chat = build_model(
        provider,
        model,
        replay="auto",
        cache=cache,
        base_url=base_url,
        effort=effort,
        allow_cloud=allow_cloud,
    )

    service = build_service(
        chat,
        mode=mode,
        namespace=namespace,
        knowledge=knowledge,
        max_usd=max_usd,
        recovery_timeout=recovery_timeout,
        approval_token=token or None,
    )
    uvicorn.run(create_app(service), host=host, port=port)


@app.command()
def mcp(
    http: bool = typer.Option(False, help="serve streamable HTTP instead of stdio"),
    port: int = typer.Option(8091),
    knowledge: str = typer.Option("runbooks", help="runbook/incident dirs (os.pathsep-joined)"),
) -> None:
    """Serve the read-only tools over MCP (the Claude Code baseline uses this)."""
    from .mcp_server import build_server

    server = build_server(read_tools(knowledge=knowledge))
    if http:
        server.run("streamable-http", port=port)
    else:
        server.run("stdio")


def build_service(
    chat,
    *,
    mode: str,
    namespace: str,
    knowledge: str,
    max_usd: str,
    recovery_timeout: float,
    approval_token: str | None,
    signals=None,
    executor_factory=None,
):
    """The service `serve` runs: in an acting mode every investigation gets an executor, a
    recovery check on its own page, and (through the executor) a rollback."""
    from .act import AlertRecoveryChecker, KubeExecutor, firing_pages
    from .api import Service
    from .tools import Signals

    signals = signals or Signals()
    make_executor = executor_factory or (lambda: KubeExecutor(namespace=namespace))

    def factory(events, approver, incident):
        acting = mode != "read-only"
        return Investigator(
            chat,
            read_tools(signals=signals, knowledge=knowledge, namespace=namespace),
            budget=Budget(max_micros=usd(max_usd)),
            mode=mode,  # type: ignore[arg-type]
            events=events,
            approver=approver,
            executor=make_executor() if acting else None,
            recovery_check=AlertRecoveryChecker(
                signals,
                incident.alert,
                timeout_seconds=recovery_timeout,
                initial_firing=firing_pages(signals),
            )
            if acting
            else None,
        )

    return Service(factory, approval_token=approval_token)
