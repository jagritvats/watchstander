# Live check: progress-aware recovery, 2026-12-08

The real service (`build_service`) with the shop scope (`examples/scope/shop.yaml`, recovery
signals included), on the local k3d cluster: real kubectl, Prometheus and HTTP. A scripted model
proposes the action, so no model was called and it cost $0. Script:
[`../../verify_recovery.py`](../../verify_recovery.py). Logs, `results.json` and each incident's
timeline are in [`run-1/`](run-1/).

| | Fault, action | Page cleared after the action | Old check (120 s, one clear poll) | New check |
|---|---|---|---|---|
| R1 | postgres-latency, restart postgres-proxy (right) | 125.7 s | failed at 120 s; escalated | **recovered** at 185.7 s (clear, then held 60 s); error ratio 0.92 -> 0 |
| R2 | settlement-bad-config, roll back settlement-worker (right) | 285.8 s | failed at 120 s; **rollback undone, `PRICING_URL=:8800` redeployed** | **recovered** at 345.8 s; dead-letter rate 0.167/s -> 0; revision 14 kept, `PRICING_URL=:8000` |
| R3 | settlement-bad-config, restart pricing-api (wrong) | did not clear | not recovered; escalated | **harm** at 120.3 s (dead-letter rate 0.65 -> 1.47/s); a restart has nothing to undo, so escalated |

R2 is the case from the question that started this: the fix was right, the alert
(`increase(...[5m])`) kept paging for almost five minutes after it, and the old check would
have reverted the fix and brought the fault back. The 1m dead-letter rate reached 0 long before
the alert cleared, which the new check counts as progress.

R3, read carefully: the dead-letter rate rose after the restart, but the fault was only 50 s
old and its rate was probably still ramping up. "Worse after the action" is a correlation, not
proof that the restart did harm. The outcome is right either way (not recovered, nothing to
undo, escalated). Had the wrong action been a rollback, it would have been undone, which for a
wrong rollback is also right.

Also checked:

- **P.** All five recovery signals in the shop scope are valid PromQL and return one series
  each on the real Prometheus.
- **Forged webhook (in R1).** The same request carried `LedgerDown`, which no rule defines, and
  a forged `summary` on the real alert. `LedgerDown` was refused ("not firing in Prometheus").
  The incident got Prometheus's own labels (`summary: More than 5% of order requests are
  failing.`), not the forged text.
- **D. RBAC from the chart** (`kubectl auth can-i` as the agent's service account):
  `patch deployments/settlement-worker` yes; `update` on it no; `patch` and `update` on
  `deployments/loadgen` scale yes; `update` or `delete` on `deployments/ledger-service` no;
  `get secrets` no.

What this run does not show: a slow consumer-lag drain (the lag faults clear in under 90 s on
this laptop), and a correct fix judged on a signal that rises before it falls (covered by unit
tests, not seen live).
