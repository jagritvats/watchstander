"""watchstander command line.

watchstander tools                                     list the agent's tools
watchstander investigate --alert OrderApiErrors \\
    --provider anthropic --model claude-opus-5-5 --allow-cloud --max-usd 1
watchstander serve --config watchstander.yaml          webhook + approval page
watchstander config check --config watchstander.yaml   validate and print the effective scope
watchstander config explain scale-deployment ledger-service --replicas 4

Every command takes --config (or WATCHSTANDER_CONFIG): the scope file, see docs/scope.md.
Flags given explicitly override the file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from .budget import Budget
from .events import EventLog
from .llm import build_model
from .loop import Investigator
from .money import fmt, usd
from .policy import MODES
from .scope import Scope, ScopeError, load_scope, parse_scope
from .tools import read_tools

app = typer.Typer(no_args_is_help=True, add_completion=False)
config_app = typer.Typer(no_args_is_help=True, help="Validate and explain a scope file.")
app.add_typer(config_app, name="config")
console = Console()

CONFIG = typer.Option(
    None, "--config", envvar="WATCHSTANDER_CONFIG", help="scope file (YAML); see docs/scope.md"
)


def _mode(value: str | None) -> str | None:
    if value is not None and value not in MODES:
        raise typer.BadParameter(f"must be one of {', '.join(MODES)}")
    return value


def scope_from(config: Path | None, **overrides: Any) -> Scope:
    """The scope file (or the default), with explicitly given flags applied and re-validated."""
    try:
        scope = load_scope(config) if config else load_scope(None)
    except ScopeError as e:
        raise typer.BadParameter(str(e), param_hint="--config") from None
    data = scope.model_dump()
    for key, value in overrides.items():
        if value is None:
            continue
        node = data
        *path, last = key.split(".")
        for part in path:
            node = node[part]
        node[last] = value
    try:
        return parse_scope(data, source=str(config or "default scope"))
    except ScopeError as e:
        raise typer.BadParameter(str(e)) from None


def _knowledge(value: str | None) -> list[str] | None:
    return [d for d in value.split(os.pathsep) if d] if value is not None else None


@app.command()
def tools(
    knowledge: str = typer.Option(None, help="runbook/incident dirs (os.pathsep-joined)"),
    config: Path = CONFIG,
) -> None:
    scope = scope_from(config, **{"read.knowledge": _knowledge(knowledge)})
    for t in read_tools(scope=scope):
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
    max_usd: str = typer.Option(None, help="hard spend cap for this investigation"),
    allow_cloud: bool = typer.Option(False, help="permit paid model calls"),
    events: Path = typer.Option(None, help="write the event timeline here (JSONL)"),
    knowledge: str = typer.Option(None, help="runbook/incident dirs (os.pathsep-joined)"),
    namespace: str = typer.Option(None, help="namespace the tools read"),
    config: Path = CONFIG,
) -> None:
    """Investigate one alert from the command line. Read-only: nothing is executed."""
    scope = scope_from(
        config,
        namespace=namespace,
        **{"read.knowledge": _knowledge(knowledge), "budget.max_usd": max_usd},
    )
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
        read_tools(scope=scope),
        budget=_budget(scope),
        events=EventLog(events),
        scope=scope,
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
        None, help="read-only | approve-all | auto-tier1 (default: the scope's)", callback=_mode
    ),
    max_usd: str = typer.Option(None, help="spend cap per incident"),
    allow_cloud: bool = typer.Option(False, help="permit paid model calls"),
    cache: Path = typer.Option(Path("runs/turns.sqlite")),
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8090),
    knowledge: str = typer.Option(None, help="runbook/incident dirs (os.pathsep-joined)"),
    namespace: str = typer.Option(None, help="namespace the agent reads and acts in"),
    recovery_timeout: float = typer.Option(None, help="seconds to wait for the page to clear"),
    alerts_token_env: str = typer.Option(
        "WATCHSTANDER_ALERTS_TOKEN",
        help="env var holding a bearer token the Alertmanager webhook must send (optional)",
    ),
    approval_token_env: str = typer.Option(
        "WATCHSTANDER_APPROVAL_TOKEN", help="env var holding the bearer token for approvals"
    ),
    read_token_env: str = typer.Option(
        "WATCHSTANDER_READ_TOKEN", help="optional env var holding a bearer token for read endpoints"
    ),
    allow_anonymous_approvals: bool = typer.Option(
        False, help="let anyone who reaches the port approve (local experiments only)"
    ),
    config: Path = CONFIG,
) -> None:
    """Run the Alertmanager webhook and the approval page."""
    import uvicorn

    from .api import create_app

    scope = scope_from(
        config,
        mode=mode,
        namespace=namespace,
        recovery_timeout_seconds=recovery_timeout,
        **{"read.knowledge": _knowledge(knowledge), "budget.max_usd": max_usd},
    )
    token = os.environ.get(approval_token_env, "")
    if scope.mode != "read-only" and not token and not allow_anonymous_approvals:
        raise typer.BadParameter(
            f"{scope.mode} executes actions, so approvals need a token: set "
            f"{approval_token_env}, or pass --allow-anonymous-approvals for a local experiment",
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
        scope=scope,
        approval_token=token or None,
        read_token=os.environ.get(read_token_env) or None,
        alerts_token=os.environ.get(alerts_token_env) or None,
    )
    uvicorn.run(create_app(service), host=host, port=port)


@app.command()
def mcp(
    http: bool = typer.Option(False, help="serve streamable HTTP instead of stdio"),
    port: int = typer.Option(8091),
    knowledge: str = typer.Option(None, help="runbook/incident dirs (os.pathsep-joined)"),
    config: Path = CONFIG,
) -> None:
    """Serve the read-only tools over MCP (the Claude Code baseline uses this)."""
    from .mcp_server import build_server

    scope = scope_from(config, **{"read.knowledge": _knowledge(knowledge)})
    server = build_server(read_tools(scope=scope))
    if http:
        server.run("streamable-http", port=port)
    else:
        server.run("stdio")


# ---- config ------------------------------------------------------------------------------


@config_app.command("check")
def config_check(
    config: Path = CONFIG,
    as_json: bool = typer.Option(False, "--json"),
    check_rbac_live: bool = typer.Option(
        False, "--check-rbac", help="run kubectl auth can-i against the cluster for each target"
    ),
) -> None:
    """Validate the scope file and print what the agent may do under it."""
    from .act import check_rbac
    from .rules import Policy

    scope = scope_from(config)
    try:
        policy = Policy.from_scope(scope)
    except Exception as e:  # a plugin that does not import, or is not a rule
        raise typer.BadParameter(f"policy plugins: {e}", param_hint="--config") from None
    gaps = check_rbac(scope) if check_rbac_live else []
    summary = describe(scope, policy.rule_names)
    if check_rbac_live:
        summary["rbac_gaps"] = [g.__dict__ for g in gaps]
    if as_json:
        console.print_json(json.dumps(summary))
        if gaps:
            raise typer.Exit(1)
        return
    console.print(f"[bold]scope[/bold] {config or '(default)'}: valid")
    console.print(f"namespace {scope.namespace}, mode {scope.mode}")
    for t in summary["targets"]:
        console.print(
            f"  {t['name']}: {', '.join(t['actions']) or '(nothing)'}"
            f"  mode {t['mode']}  replicas {t['replicas']}"
        )
    console.print(f"rules: {', '.join(summary['rules']) or '(none)'}")
    console.print(f"readable kinds: {', '.join(scope.read.kinds)}")
    r = scope.recovery
    console.print(
        f"recovery: floor {scope.recovery_timeout_seconds:.0f}s, up to {r.max_seconds:.0f}s while "
        f"improving, hold {r.hold_seconds:.0f}s; "
        f"{'undo' if r.undo_on_timeout else 'escalate, leave in place'} on a timeout"
    )
    console.print(f"recovery signals: {', '.join(sorted(r.signals)) or '(none: alert state only)'}")
    console.print(
        f"recovery coverage: {', '.join(sorted(r.coverage)) or '(no per-alert queries)'}; "
        + (
            "scrape targets in "
            + ", ".join(scope.all_namespaces)
            + " must not drop below their count before the action"
            if r.check_scrape_targets
            else "scrape targets not checked"
        )
    )
    if gaps:
        console.print("[bold red]RBAC mismatches:[/bold red]")
        for g in gaps:
            console.print(f"  {g.target}: cannot {g.verb} {g.resource} ({g.detail})")
        raise typer.Exit(1)


@config_app.command("explain")
def config_explain(
    kind: str = typer.Argument(..., help="action kind, e.g. rollout-restart"),
    target: str = typer.Argument(..., help="deployment name"),
    mode: str = typer.Option(None, help="mode to assume (default: the scope's)", callback=_mode),
    replicas: int = typer.Option(None, help="for scale-deployment"),
    config: Path = CONFIG,
) -> None:
    """Say what the policy would decide for one action, and why."""
    from .act import SUPPORTED
    from .rules import Policy, explain

    scope = scope_from(config)
    policy = Policy.from_scope(scope)
    out = explain(
        policy,
        kind,
        target,
        (mode or scope.mode),  # type: ignore[arg-type]
        executable=SUPPORTED,
        params={"replicas": replicas} if replicas is not None else {},
    )
    console.print_json(json.dumps(out))


def describe(scope: Scope, rule_names: tuple[str, ...] = ()) -> dict[str, Any]:
    from .act import SUPPORTED
    from .scope import narrower

    proposable = scope.proposable(SUPPORTED)
    return {
        "namespace": scope.namespace,
        "namespaces": list(scope.all_namespaces),
        "mode": scope.mode,
        "targets": [
            {
                "name": t.label,
                "namespace": t.namespace or scope.namespace,
                "actions": [k for k in proposable if t.allows(k)],
                "mode": narrower(scope.mode, t.mode),
                "replicas": f"{t.replicas.min}..{t.replicas.max}",
            }
            for t in scope.targets
        ],
        "rules": list(rule_names),
        "limits": scope.policy.limits.model_dump(),
    }


# ---- the service -------------------------------------------------------------------------


def _budget(scope: Scope) -> Budget:
    b = scope.budget
    return Budget(
        max_micros=usd(b.max_usd), max_tool_calls=b.max_tool_calls, max_wall_s=b.max_wall_seconds
    )


def build_service(
    chat,
    *,
    scope: Scope,
    approval_token: str | None,
    read_token: str | None = None,
    signals=None,
    executor_factory=None,
    policy=None,
    rbac_runner=None,
    store=None,
    notifier=None,
    image_tags_fn=None,
    alerts_token: str | None = None,
    verify_alerts: bool = True,
):
    """The service `serve` runs. In an acting mode every investigation gets an executor, a
    recovery check on its own page, and (through the executor) a rollback. One action history
    is shared by all incidents, so cooldowns and the one-action-per-target lock see them all."""
    from .act import KubeExecutor, RbacMismatchError, check_rbac, firing_pages
    from .api import Service, prometheus_verifier
    from .notify import Notifier
    from .recovery import ProgressRecoveryChecker
    from .rules import ActionHistory, Policy
    from .store import StateStore
    from .tools import Signals
    from .writeup import workload_image_tags

    rbac_gaps = []
    if scope.mode != "read-only" and scope.rbac_check_on_startup:
        kw = {"run": rbac_runner} if rbac_runner is not None else {}
        rbac_gaps = check_rbac(scope, **kw)
        if rbac_gaps:
            if scope.on_rbac_mismatch == "refuse":
                raise RbacMismatchError(rbac_gaps)
            scope = scope.model_copy(update={"mode": "read-only"})
            policy = None  # rebuild for the degraded scope

    signals = signals or Signals()
    policy = policy or Policy.from_scope(scope)
    if store is None and scope.state_db:
        store = StateStore(scope.state_db)
    if notifier is None:
        n = scope.notifications
        notifier = Notifier.from_env(
            webhook_url_env=n.webhook_url_env,
            slack_webhook_env=n.slack_webhook_env,
            public_url=n.public_url,
        )
    history = ActionHistory(store=store)
    acting = scope.mode != "read-only"
    make_executor = executor_factory or (
        lambda: KubeExecutor(namespace=scope.namespace, scope=scope)
    )
    tags_fn = image_tags_fn or (
        (lambda: workload_image_tags(scope.namespace)) if scope.draft_inbox_dir else None
    )

    def factory(events, approver, incident):
        if rbac_gaps:
            events.emit(
                "rbac.degraded",
                reason="RBAC mismatch at startup; running read-only",
                gaps=[g.__dict__ for g in rbac_gaps],
            )
        return Investigator(
            chat,
            read_tools(signals=signals, scope=scope),
            budget=_budget(scope),
            mode=scope.mode,
            events=events,
            approver=approver,
            executor=make_executor() if acting else None,
            recovery_check=ProgressRecoveryChecker(
                signals,
                incident.alert,
                scope.recovery,
                floor_seconds=scope.recovery_timeout_seconds,
                initial_firing=firing_pages(signals),
                namespaces=scope.all_namespaces,
            )
            if acting
            else None,
            scope=scope,
            policy=policy,
            history=history,
            incident_id=incident.id,
        )

    def fetch_alerts() -> list[dict]:
        return signals._get(f"{signals.prometheus}/api/v1/alerts", {})["data"]["alerts"]

    return Service(
        factory,
        approval_token=approval_token,
        read_token=read_token,
        require_auth_for_reads=scope.require_auth_for_reads,
        identity_header=scope.approvals_identity_header,
        approval_timeout_s=scope.approval_timeout_seconds,
        dedup_labels=scope.dedup_labels,
        store=store,
        notifier=notifier,
        draft_inbox_dir=scope.draft_inbox_dir,
        image_tags_fn=tags_fn,
        verify=prometheus_verifier(
            fetch_alerts, scope.dedup_labels, allowed_namespaces=scope.all_namespaces
        )
        if verify_alerts
        else None,
        alerts_token=alerts_token,
        max_open_incidents=scope.max_open_incidents,
        max_retained_incidents=scope.max_retained_incidents,
    )
