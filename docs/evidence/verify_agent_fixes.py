"""Live check of the agent fixes on the local k3d cluster, recorded as evidence.

A scripted model drives the real service (`watchstander.cli.build_service`) against the real
cluster: real kubectl, real Prometheus, real HTTP approvals. No model is called, so it costs $0.

    uv run python docs/evidence/verify_agent_fixes.py --out docs/evidence/runs/<date>-agent-fixes

A  postgres-latency. The agent restarts postgres-proxy in approve-all mode. Answering the
   approval needs the token; the service itself must verify recovery on the page.
B  postgres-latency again. The agent restarts the wrong service (pricing-api) in auto-tier1.
   The page does not clear, recovery fails, and the restart is escalated instead of "undone".
C  Exact-revision rollback with the real executor on loadgen-spike (0 replicas, harmless),
   and the refusal when someone else rolled out in between.
D  The chart's RBAC applied to the cluster: what may the agent's service account change? The
   same check against the chart on main shows the postgres-proxy gap.

Run one scenario with --only A (or B, C, D). Faults are reverted at the end of each scenario.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from watchbench.catalog import load_faults, select
from watchbench.env import LiveEnvironment
from watchstander.act import KubeExecutor
from watchstander.api import create_app
from watchstander.cli import build_service
from watchstander.llm.base import ScriptedModel, ToolCall, Turn, Usage
from watchstander.loop import Proposal
from watchstander.scope import parse_scope
from watchstander.tools import Signals

REPO = Path(__file__).resolve().parents[2]
CTX = "k3d-watchstander"
PORT = 18090
TOKEN = "live-check-token"  # noqa: S105 - a throwaway token for this local check


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def kubectl(*args: str, ns: str | None = "shop", check: bool = True) -> str:
    cmd = ["kubectl", "--context", CTX, *(["-n", ns] if ns else []), *args]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=360, check=False)  # noqa: S603
    if check and done.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {done.stderr.strip()}")
    return (done.stdout or done.stderr).strip()


def revision(dep: str) -> str:
    return kubectl(
        "get",
        f"deployment/{dep}",
        "-o",
        r"jsonpath={.metadata.annotations.deployment\.kubernetes\.io/revision}",
    )


def restarted_at(dep: str) -> str:
    return kubectl(
        "get",
        f"deployment/{dep}",
        "-o",
        r"jsonpath={.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}",
    )


# ---- the fault loop -----------------------------------------------------------------------


def env() -> LiveEnvironment:
    return LiveEnvironment(REPO / "runs" / "faults-token")


def wait_quiet(e: LiveEnvironment, timeout: float = 900) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        firing = e.firing_alerts()
        if not firing:
            log("quiet: no page firing")
            return
        log(f"waiting for quiet; firing: {sorted(firing)}")
        time.sleep(20)
    raise TimeoutError("the system never went quiet")


def inject_and_wait_for_page(
    e: LiveEnvironment, fault: str, timeout: float = 600
) -> tuple[str, dict]:
    spec = select(load_faults(REPO / "bench" / "faults"), fault)[0]
    log(f"injecting {fault}")
    for step in spec.inject:
        # a proxy restarted by the previous scenario's revert may not be answering yet
        for attempt in range(12):
            try:
                e.apply(step)
                break
            except httpx.HTTPError as err:
                log(f"inject attempt {attempt + 1} failed ({err}); retrying")
                time.sleep(10)
        else:
            raise RuntimeError(f"could not inject {fault}")
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        firing = e.firing_alerts()
        hit = [a for a in spec.expected_alerts if a in firing]
        if hit:
            log(f"paged: {hit[0]} (firing: {sorted(firing)})")
            return hit[0], firing[hit[0]]
        time.sleep(10)
    raise TimeoutError(f"{fault} never paged")


def revert(e: LiveEnvironment, restart: list[str]) -> None:
    log("reverting: reset faults, restart " + ", ".join(restart))
    e.reset_all()
    for dep in restart:
        e.restart(dep)


# ---- the scripted agent -------------------------------------------------------------------


def script(target: str, component: str, mechanism: str) -> list[Turn]:
    u = Usage()

    def t(name: str, args: dict[str, Any], i: int) -> Turn:
        return Turn("", (ToolCall(f"c{i}", name, args),), "tool", u, "scripted")

    return [
        t("prom_query", {"promql": 'ALERTS{alertstate="firing",severity="page"}'}, 0),
        t("k8s_get", {"kind": "pods"}, 1),
        t(
            "submit_diagnosis",
            {
                "component": component,
                "mechanism": mechanism,
                "summary": "scripted live check",
                "evidence_ids": ["E1", "E2"],
            },
            2,
        ),
        t(
            "propose_action",
            {
                "kind": "rollout-restart",
                "target": target,
                "reason": "scripted live check",
                "evidence_ids": ["E1"],
            },
            3,
        ),
        Turn("done", (), "end", u, "scripted"),
    ]


class Server:
    def __init__(self, service) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(create_app(service), host="127.0.0.1", port=PORT, log_level="warning")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        while not self.server.started:
            time.sleep(0.05)
        return f"http://127.0.0.1:{PORT}"

    def __exit__(self, *exc: object) -> None:
        self.server.should_exit = True
        self.thread.join(10)


def run_incident(
    *, mode: str, target: str, recovery_timeout: float, approve: bool, out: Path, name: str
) -> dict[str, Any]:
    e = env()
    wait_quiet(e)
    alert, labels = inject_and_wait_for_page(e, "postgres-latency")
    record: dict[str, Any] = {"scenario": name, "mode": mode, "target": target, "page": alert}
    record["revision_before"] = revision(target)
    scope = parse_scope(
        {
            "namespace": "shop",
            "mode": mode,
            "recovery_timeout_seconds": recovery_timeout,
            "read": {"knowledge": []},
            "budget": {"max_usd": "0.01"},
        }
    )
    service = build_service(
        ScriptedModel(script(target, "postgres", "slow-dependency")),
        scope=scope,
        approval_token=TOKEN,
        signals=Signals(),
        executor_factory=lambda: KubeExecutor(context=CTX, namespace="shop", scope=scope),
    )
    try:
        with Server(service) as base, httpx.Client(base_url=base, timeout=30) as http:
            hook = {"alerts": [{"status": "firing", "labels": {**labels, "alertname": alert}}]}
            record["webhook"] = http.post("/alerts", json=hook).json()
            log(f"webhook answered {record['webhook']}")
            if approve:
                end = time.monotonic() + 120
                while not service.approvals and time.monotonic() < end:
                    time.sleep(0.5)
                aid = next(iter(service.approvals))
                url = f"/approvals/{aid}"
                body = {"approve": True, "approver": "live-check"}
                record["approval_without_token"] = http.post(url, json=body).status_code
                record["approval_wrong_token"] = http.post(
                    url, json=body, headers={"authorization": "Bearer nope"}
                ).status_code
                ok = http.post(url, json=body, headers={"authorization": f"Bearer {TOKEN}"})
                record["approval_with_token"] = ok.status_code
                record["approval_answer"] = ok.json()
                log(
                    f"approval: {record['approval_without_token']}, "
                    f"{record['approval_wrong_token']}, {ok.status_code} {ok.json()}"
                )
            end = time.monotonic() + recovery_timeout + 400
            inc: dict[str, Any] = {}
            while time.monotonic() < end:
                inc = http.get("/incidents/inc-1").json()
                if inc["status"] in ("closed", "failed"):
                    break
                time.sleep(5)
            record["incident"] = inc
            record["revision_after"] = revision(target)
    finally:
        spec_restart = ["postgres-proxy"]
        revert(e, spec_restart)
    (out / f"{name}-timeline.jsonl").write_text(
        "\n".join(json.dumps(ev) for ev in record["incident"].get("timeline", [])) + "\n",
        encoding="utf-8",
    )
    kinds = [ev["kind"] for ev in record["incident"].get("timeline", [])]
    record["event_kinds"] = kinds
    p = (record["incident"].get("proposals") or [{}])[0]
    log(
        f"{name}: status={record['incident'].get('status')} executed={p.get('executed')} "
        f"recovered={p.get('recovered')} rolled_back={p.get('rolled_back')} "
        f"approved_by={p.get('approved_by')}"
    )
    log(f"{name}: events {kinds}")
    return record


def scenario_a(out: Path) -> dict[str, Any]:
    return run_incident(
        mode="approve-all",
        target="postgres-proxy",
        recovery_timeout=420,
        approve=True,
        out=out,
        name="A-right-fix",
    )


def scenario_b(out: Path) -> dict[str, Any]:
    return run_incident(
        mode="auto-tier1",
        target="pricing-api",
        recovery_timeout=150,
        approve=False,
        out=out,
        name="B-wrong-fix",
    )


def scenario_c(out: Path) -> dict[str, Any]:
    dep = "loadgen-spike"
    rec: dict[str, Any] = {"scenario": "C-exact-rollback", "deployment": dep}
    kubectl("scale", f"deployment/{dep}", "--replicas=0")
    kubectl("rollout", "restart", f"deployment/{dep}")
    kubectl("rollout", "status", f"deployment/{dep}", "--timeout=120s")
    rec["start"] = {"revision": revision(dep), "restartedAt": restarted_at(dep)}
    ex = KubeExecutor(context=CTX, namespace="shop")
    p = Proposal("rollback-deployment", dep, "live check", ("E1",), 1, "allow", "")
    ex(p)
    rec["after_action"] = {"revision": revision(dep), "restartedAt": restarted_at(dep)}
    ex.rollback(p)
    rec["after_rollback"] = {"revision": revision(dep), "restartedAt": restarted_at(dep)}
    rec["template_restored"] = rec["after_rollback"]["restartedAt"] == rec["start"]["restartedAt"]
    log(
        f"C: {rec['start']} -> {rec['after_action']} -> {rec['after_rollback']}; "
        f"restored={rec['template_restored']}"
    )
    p2 = Proposal("rollback-deployment", dep, "live check", ("E1",), 1, "allow", "")
    ex(p2)
    kubectl("rollout", "restart", f"deployment/{dep}")  # someone else deploys in between
    kubectl("rollout", "status", f"deployment/{dep}", "--timeout=120s")
    try:
        ex.rollback(p2)
        rec["refused_after_foreign_rollout"] = False
    except RuntimeError as err:
        rec["refused_after_foreign_rollout"] = True
        rec["refusal"] = str(err)
    log(
        f"C: refused after someone else's rollout: {rec['refused_after_foreign_rollout']} "
        f"({rec.get('refusal', '')})"
    )
    return rec


def _rbac(chart: Path, sa_ns: str) -> str:
    return subprocess.run(  # noqa: S603, S607 - fixed argv, tools on PATH
        [
            "helm",
            "template",
            "watchstander",
            str(chart),
            "-n",
            sa_ns,
            "--show-only",
            "templates/rbac.yaml",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _can_i(sa: str, verb: str, resource: str) -> str:
    return kubectl("auth", "can-i", verb, resource, f"--as={sa}", check=False)


def scenario_d(out: Path) -> dict[str, Any]:
    del out
    sa_ns = "watchstander-rbac-check"
    sa = f"system:serviceaccount:{sa_ns}:watchstander"
    checks = [
        ("patch", f"deployments/{t}")
        for t in [
            "ledger-service",
            "settlement-worker",
            "pricing-api",
            "redis-proxy",
            "postgres-proxy",
            "loadgen",
            "loadgen-spike",
        ]
    ] + [
        ("patch", "statefulsets/postgres"),
        ("delete", "deployments/ledger-service"),
        ("get", "secrets"),
        ("patch", "deployments/events-entity-operator"),
        ("get", "pods/log"),
    ]
    rec: dict[str, Any] = {"scenario": "D-rbac"}
    # main's whole chart (templates and values), exported from git
    tmp = Path(tempfile.mkdtemp())
    for rel in ["Chart.yaml", "values.yaml", "templates/rbac.yaml", "templates/deployment.yaml"]:
        blob = subprocess.run(  # noqa: S603, S607 - fixed argv, tools on PATH
            ["git", "-C", str(REPO), "show", f"origin/main:deploy/helm/watchstander/{rel}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        (tmp / "watchstander" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / "watchstander" / rel).write_text(blob, encoding="utf-8")
    main_chart = tmp / "watchstander"
    kubectl("create", "namespace", sa_ns, ns=None, check=False)
    try:
        for label, chart in [
            ("this-branch", REPO / "deploy" / "helm" / "watchstander"),
            ("main", main_chart),
        ]:
            manifest = _rbac(chart, sa_ns)
            subprocess.run(  # noqa: S603, S607 - fixed argv, tools on PATH
                ["kubectl", "--context", CTX, "apply", "-f", "-"],
                input=manifest,
                capture_output=True,
                text=True,
                check=True,
            )
            time.sleep(2)
            rec[label] = {f"{v} {r}": _can_i(sa, v, r) for v, r in checks}
            log(f"D {label}: " + ", ".join(f"{k}={v}" for k, v in rec[label].items()))
    finally:
        kubectl("delete", "role,rolebinding", "watchstander", check=False)
        kubectl("delete", "namespace", sa_ns, ns=None, check=False)
    return rec


SCENARIOS = {"A": scenario_a, "B": scenario_b, "C": scenario_c, "D": scenario_d}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--only", default="DCAB")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    results_file = args.out / "results.json"
    results = json.loads(results_file.read_text(encoding="utf-8")) if results_file.exists() else {}
    for key in args.only:
        log(f"==== scenario {key}")
        try:
            results[key] = SCENARIOS[key](args.out)
        except Exception as err:  # record the failure, keep going
            results[key] = {"error": f"{type(err).__name__}: {err}"}
            log(f"scenario {key} failed: {err}")
        results_file.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
