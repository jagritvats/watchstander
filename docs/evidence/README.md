# Evidence

Screenshots and records from real runs, not mock-ups. Each one says where it came from.

## 2026-12-11: negative evidence (no live run)

An empty query result now says whether its source was collecting, and the ledger marks the
unverified kind; claims resting only on failed or unverified results are rejected; recovery
needs the data behind the page to still be there; tool output reaches the model fenced as data;
and two adversarial watchbench faults. The k3d cluster was down, so this one has unit tests and
no live run: [`audit-2026-12-11.md`](audit-2026-12-11.md).

## 2026-12-08: progress-aware recovery, and an audit

After the right fix, the dead-letter page kept firing for 285.8 s and the postgres-latency page
for 125.7 s; the old fixed 120 s check would have undone the first (redeploying the bad config)
and escalated the second. The new check verified both, caught a wrong fix, refused a forged
webhook, and the narrowed RBAC was checked with `can-i`.
[`runs/2026-12-08-recovery/`](runs/2026-12-08-recovery/), script:
[`verify_recovery.py`](verify_recovery.py). The three reviews that found the rest, and why the
recovery bug went unnoticed: [`audit-2026-12-08.md`](audit-2026-12-08.md).

## 2026-12-07: the agent fixes, checked live before merging

The real service (as `watchstander serve` builds it) against the k3d cluster, with a scripted
model ($0): approvals over HTTP with a token, the right fix verified by the service's own recovery
check, a wrong fix caught by the new page it caused and escalated, exact-revision rollback, and
the chart's RBAC against main's. The first run found a bug in the recovery check (item 20 below).
[`runs/2026-12-07-agent-fixes/`](runs/2026-12-07-agent-fixes/), script:
[`verify_agent_fixes.py`](verify_agent_fixes.py).

## 2026-12-03: three faults on k3d, captured while they happened

The oracle (a scripted agent that knows each answer) ran `ledger-pool-exhaustion`,
`kafka-poison-dlq` and `redis-latency` on the local k3d cluster. It scored 1.00 on each:
[`runs/2026-12-03-oracle/`](runs/2026-12-03-oracle/) has the runner's log and the scored records.

| file | what it shows |
|---|---|
| [`img/grafana-whole-run.png`](img/grafana-whole-run.png) | the shop dashboard across all three incidents |
| [`img/grafana-OrderApiErrors.png`](img/grafana-OrderApiErrors.png) | pool exhaustion: 5xx ratio to ~75%, p95 to ~5.5 s, ~70 requests waiting on 10 connections |
| [`img/grafana-SettlementDeadLetters.png`](img/grafana-SettlementDeadLetters.png) | the longest dead-letter window (Redis latency) |
| [`img/grafana-OrderApiSlow.png`](img/grafana-OrderApiSlow.png) | the latency page during pool exhaustion |
| [`img/logs-ledger-pool-exhausted.png`](img/logs-ledger-pool-exhausted.png) | Loki: `HikariPool-1 - Connection is not available ... (total=10, active=10, idle=0, waiting=67)` |
| [`img/logs-settlement-dead-lettered.png`](img/logs-settlement-dead-lettered.png) | Loki: the worker dead-lettering orders after pricing calls fail |
| [`img/trace-ledger-kafka-settlement-pricing.png`](img/trace-ledger-kafka-settlement-pricing.png) | one order traced through ledger → Postgres → Kafka → settlement → pricing → Redis (18 spans, 3 services) |
| [`img/replay-site.png`](img/replay-site.png) | the static incident-replay site built from this run (`watchbench site`) |
| [`img/live/`](img/live/) | taken during the run by [`capture_live.py`](capture_live.py): Alertmanager while each page fired, and the dashboard 75 s in |

The framed shots come from [`capture.py`](capture.py), which finds each incident's window in
Prometheus' alert history; [`manifest.json`](manifest.json) lists them with their windows.

## 2026-12-02: AWS (EKS)

The same stack on EKS, applied and destroyed in one session: [`aws/`](aws/) has the cluster, a
trace from inside it and the teardown check;
[`img/eks-grafana-shop-overview.png`](img/eks-grafana-shop-overview.png) is its dashboard.

## Problems found by running it

[`found-live.md`](found-live.md): twenty-one problems that passed the unit tests and failed on a real
cluster, with cause and fix.
