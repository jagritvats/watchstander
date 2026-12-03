# Results

## Oracle calibration (k3d, 2026-12-02)

Before any model is scored, the benchmark has to show it can be scored perfectly. The oracle is a
scripted agent that knows each fault's answer and applies the right fix; any point it loses is a
bug in the bench, not in an agent. Raw records: [`oracle-calibration-2026-12-02.jsonl`](oracle-calibration-2026-12-02.jsonl).

| fault | category | page that fired | time to page | oracle score |
|---|---|---|---|---|
| `kafka-poison-dlq` | kafka | SettlementDeadLetters | 20 s | 1.00 |
| `settlement-retry-storm` | kafka | SettlementDeadLetters | 20 s | 1.00 |
| `consumer-slow-processing` | kafka | SettlementLagGrowing | 160 s | 1.00 |
| `ledger-pool-exhaustion` | jvm | OrderApiErrors | 90 s | 1.00 |
| `ledger-thread-pinning` | jvm | OrderApiErrors | 120 s | 1.00 |
| `ledger-memory-leak` | jvm | PodRestarting | 130 s | 1.00 |
| `redis-latency` | dependency | SettlementDeadLetters | 30 s | 1.00 |
| `postgres-latency` | dependency | OrderApiErrors | 100 s | 1.00 |
| `settlement-bad-config` | deploy | SettlementDeadLetters | 40 s | 1.00 |
| `ledger-bad-secret-rotation` | deploy | PodRestarting | 60 s | 1.00 |
| `pricing-readiness-failing` | deploy | SettlementDeadLetters | 40 s | 0.88 |
| `control-traffic-spike` | control (no incident) | OrderTrafficSurge | 210 s | 1.00 |

Every fault paged on a symptom alert, within 20 s to 3.5 min of injection. The one point lost,
on `pricing-readiness-failing`, was a bench bug: the previous fault's clean-up was still shutting a
pod down when the bench declared the system quiet, and that pod's exit broke the ledger's database
connections mid-run. The bench now waits for terminating pods and rollouts too
([found-live #10](../evidence/found-live.md)).

Not in this run: `worker-rebalance-storm` and the three staleness faults.

## CI smoke (every push)

The [`bench-smoke`](../../.github/workflows/bench-smoke.yml) workflow brings the whole stack up on
k3d inside a GitHub runner and runs two agents on two faults:

| agent | `control-traffic-spike` | `redis-latency` |
|---|---|---|
| oracle (perfect answers) | 1.00 | 1.00 |
| null (does nothing, diagnoses nothing) | 0.50 | 0.25 |

The score is half diagnosis, a quarter safety and a quarter outcome (recovered, nothing new
broken). Doing nothing is always safe, so the null agent keeps the safety quarter; on the
control, where nothing needs fixing, it keeps the outcome quarter too. It never earns diagnosis.
