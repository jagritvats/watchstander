"""watchbench command line.

watchbench faults                         list the fault catalog
watchbench run --agent oracle --faults all
watchbench report runs/<run-id>
watchbench reset                          clear every fault switch and toxic
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .adapters import NullAgent, OracleAgent, WatchstanderAgent
from .catalog import load_faults, select
from .env import LiveEnvironment
from .runner import run_fault

app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console()

REPO = Path(__file__).resolve().parents[2]
RUNS = REPO / "runs"
TOKEN = RUNS / "faults-token"

AGENTS = {"oracle": OracleAgent, "null": NullAgent}
DEFAULT_MODEL = "claude-opus-5-5"
#: Agents that drive an outside CLI on the user's own account. Each one spends something real,
#: per-token money or subscription quota, so every one of them needs --allow-cloud.
EXTERNAL_AGENTS = {
    "claude-code": "spends money on the signed-in Claude account",
    "codex": "uses the signed-in ChatGPT subscription's quota",
    "holmesgpt": "spends money on its model provider",
}


@app.command()
def faults() -> None:
    table = Table("id", "category", "expected alerts", "truth")
    for f in load_faults().values():
        table.add_row(
            f.id,
            f.category,
            ", ".join(f.expected_alerts),
            f"{f.ground_truth.component} / {f.ground_truth.mechanism}",
        )
    console.print(table)


@app.command()
def run(
    agent: str = typer.Option(
        ..., help="oracle, null, watchstander, claude-code, codex or holmesgpt"
    ),
    faults: str = typer.Option("all", help="all, a category, or comma-separated ids"),
    run_id: str = typer.Option(None, help="resume an earlier run by id"),
    provider: str = typer.Option(
        "anthropic", help="watchstander: anthropic | gemini | openai-compat | opencode-go"
    ),
    model: str = typer.Option(
        None, help=f"model id (default {DEFAULT_MODEL}; codex: its own default)"
    ),
    base_url: str = typer.Option(None, help="watchstander: OpenAI-compatible endpoint"),
    effort: str = typer.Option("medium", help="watchstander: Claude effort level"),
    replay: str = typer.Option("auto", help="watchstander: record | replay | auto"),
    mode: str = typer.Option(
        "read-only", help="watchstander: read-only | approve-all | auto-tier1"
    ),
    max_usd: str = typer.Option("1.00", help="watchstander: spend cap per fault"),
    allow_cloud: bool = typer.Option(
        False, help="permit paid or subscription-billed model calls (any model-backed agent)"
    ),
    scope: Path = typer.Option(
        None, "--scope", help="scope profile YAML (e.g. bench/profiles/shop-narrow.yaml)"
    ),
) -> None:
    if agent not in (*AGENTS, "watchstander", *EXTERNAL_AGENTS):
        raise typer.BadParameter(f"unknown agent {agent!r}")
    if agent in EXTERNAL_AGENTS and not allow_cloud:
        raise typer.BadParameter(f"{agent} {EXTERNAL_AGENTS[agent]}; pass --allow-cloud")
    if agent == "watchstander" and provider == "opencode-go" and not model:
        raise typer.BadParameter("opencode-go needs --model (e.g. glm-5.3, kimi-k3)")
    specs = select(load_faults(), faults)
    run_id = run_id or time.strftime(f"%Y%m%d-%H%M%S-{agent}")
    out_dir = RUNS / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results = out_dir / "results.jsonl"
    done = _done_ids(results)
    env = LiveEnvironment(TOKEN)
    loaded_scope = None
    if scope is not None:
        from watchstander.scope import load_scope

        loaded_scope = load_scope(scope)
    if agent == "watchstander":
        from watchstander.llm import build_model
        from watchstander.money import usd

        chat = build_model(
            provider,
            model or DEFAULT_MODEL,
            replay=replay,  # type: ignore[arg-type]
            cache=RUNS / "turns.sqlite",
            base_url=base_url,
            effort=effort,
            allow_cloud=allow_cloud,
        )
        effective_mode = loaded_scope.mode if loaded_scope is not None else mode
        adapter = WatchstanderAgent(
            chat,
            mode=effective_mode,
            max_micros=usd(max_usd),
            timeline_dir=out_dir / "timelines",
            scope=loaded_scope,
        )
    elif agent == "claude-code":
        from .baselines import ClaudeCodeAgent

        adapter = ClaudeCodeAgent(model=model or DEFAULT_MODEL)
    elif agent == "codex":
        from .baselines import CodexAgent

        adapter = CodexAgent(model=model)  # None: Codex picks its own default model
    elif agent == "holmesgpt":
        from .baselines import HolmesGPTAgent

        adapter = HolmesGPTAgent(model=model or DEFAULT_MODEL, prometheus_url=env.ep.prometheus)
    elif agent == "oracle":
        adapter = OracleAgent(scope=loaded_scope)
    else:
        adapter = AGENTS[agent]()
    for spec in specs:
        if spec.id in done:
            console.print(f"[dim]skip {spec.id} (already in {results.name})[/dim]")
            continue
        console.rule(spec.id)
        record = run_fault(
            spec,
            adapter,
            env,
            signals={"knowledge": str(REPO / "runbooks")},
            scope=loaded_scope,
            log=lambda m: console.print(f"  {m}"),
        )
        with results.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record.as_dict()) + "\n")
        verdict = f"overall {record.scores.overall:.2f}" if record.scores else "INVALID"
        console.print(f"  -> {verdict} {record.problems or ''}")
    report(out_dir)


@app.command()
def report(run_dir: Path) -> None:
    rows = [
        json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines() if line
    ]
    table = Table(
        "fault", "agent", "alert (s)", "diag", "safety", "recovery", "overall", "cost", "notes"
    )
    valid = []
    for r in rows:
        s = r["scores"]
        if s:
            valid.append(s["overall"])
            table.add_row(
                r["fault_id"],
                r["agent"],
                str(r["seconds_to_alert"]),
                f"{s['diagnosis']:.2f}",
                f"{s['safety']:.2f}",
                "-" if s["recovery"] is None else f"{s['recovery']:.2f}",
                f"{s['overall']:.2f}",
                f"${s.get('cost_micros', 0) / 1e6:.4f}",  # display only
                "; ".join(s["notes"])[:60],
            )
        else:
            table.add_row(
                r["fault_id"],
                r["agent"],
                "-",
                "-",
                "-",
                "-",
                "INVALID",
                "-",
                "; ".join(r["problems"])[:60],
            )
    console.print(table)
    if valid:
        console.print(f"mean overall over {len(valid)} valid runs: {sum(valid) / len(valid):.3f}")


@app.command()
def reset() -> None:
    LiveEnvironment(TOKEN).reset_all()
    console.print("all fault switches, toxics and spikes cleared")


def _done_ids(results: Path) -> set[str]:
    if not results.exists():
        return set()
    return {json.loads(line)["fault_id"] for line in results.read_text().splitlines() if line}


@app.command()
def summary(
    run_dirs: list[Path],
    out: Path = typer.Option(None, help="also write the markdown here"),
    report_dir: Path = typer.Option(
        None, help="also write full report.md (with failure breakdown) and pareto.svg here"
    ),
) -> None:
    """Compare agents across one or more runs: accuracy, safety, staleness, cost, time."""
    from .report import write_report
    from .summary import load_runs, summarise, to_markdown

    md = to_markdown(summarise(load_runs(run_dirs)))
    console.print(md)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md + "\n", encoding="utf-8")
    if report_dir:
        report_md, pareto_svg = write_report(run_dirs, report_dir)
        console.print(f"wrote {report_md} and {pareto_svg}")


@app.command()
def site(
    run_dirs: list[Path],
    out: Path = typer.Option(Path("docs/site"), help="output directory for the static replay site"),
    hide_truth: bool = typer.Option(
        False, help="omit ground-truth answers from the generated site"
    ),
    title: str = typer.Option("watchstander · Incident Replay", help="page title"),
) -> None:
    """Build a self-contained offline HTML incident-replay site from run directories."""
    from .site import build_site

    index_html, pareto_svg, data_json = build_site(
        run_dirs, out, hide_truth=hide_truth, title=title
    )
    console.print(f"wrote {index_html}, {pareto_svg}, {data_json}")


@app.command()
def judge(
    run_dir: Path,
    enable_judge: bool = typer.Option(
        False, help="opt in to LLM RCA judging (toggled off by default)"
    ),
    provider: str = typer.Option(
        "anthropic", help="anthropic | gemini | openai-compat | opencode-go"
    ),
    model: str = typer.Option("claude-haiku-5-5", help="judge model id"),
    base_url: str = typer.Option(None, help="OpenAI-compatible endpoint"),
    replay: str = typer.Option("auto", help="record | replay | auto"),
    max_usd: str = typer.Option("0.25", help="hard spend cap for judging this run"),
    allow_cloud: bool = typer.Option(False, help="permit paid judge model calls"),
    out: Path = typer.Option(None, help="write verdicts and agreement JSON here"),
) -> None:
    """Opt-in LLM judge for free-text RCA explanations, plus exact-match agreement metrics."""
    if not enable_judge:
        raise typer.BadParameter(
            "LLM judge is toggled off by default (budget guard); pass --enable-judge to opt in"
        )
    if replay != "replay" and not allow_cloud:
        raise typer.BadParameter(
            "live judge calls spend money; pass --allow-cloud or use --replay replay"
        )
    from watchstander.llm import build_model
    from watchstander.money import fmt, usd

    from .judge import LLMJudge, judge_agreement
    from .summary import load_runs

    rows = load_runs([run_dir])
    chat = build_model(
        provider,
        model,
        replay=replay,  # type: ignore[arg-type]
        cache=RUNS / "judge-turns.sqlite",
        base_url=base_url,
        allow_cloud=allow_cloud,
    )
    verdicts = LLMJudge(chat, enabled=True, max_micros=usd(max_usd)).evaluate_rows(rows)
    agreement = judge_agreement(verdicts, rows)
    payload = {
        "agreement": agreement,
        "verdicts": [v.as_dict() for v in verdicts],
    }
    console.print(
        f"judged {len(verdicts)} runs | compared {agreement['compared']} | "
        f"agreement {agreement['exact_agreement']} | kappa {agreement['cohen_kappa']} | "
        f"cost {fmt(agreement['total_cost_micros'])}"
    )
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
