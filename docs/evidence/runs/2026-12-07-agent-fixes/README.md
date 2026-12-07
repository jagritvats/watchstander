# 2026-12-07: the agent fixes, checked live on k3d

Before merging the agent fixes (PR #1), the real service ran against the real cluster:
[`verify_agent_fixes.py`](../../verify_agent_fixes.py) builds the service exactly as
`watchstander serve` does (`cli.build_service`), with real kubectl, real Prometheus and real HTTP
approvals. Only the model is scripted, so the run cost $0 and the agent's choices are fixed: the
point is to check what the harness does with them.

## Run 1: found a bug

[`run-1/`](run-1/) (`run.log`, `results.json`, the incident timelines)

| scenario | expected | seen |
|---|---|---|
| C: exact-revision rollback (loadgen-spike, 0 replicas) | the undo restores the exact template, and is refused after someone else's rollout | as expected: revision 5 → 6 (action) → 7 (undo), template `restartedAt` back to its value at revision 5; after a foreign rollout: "loadgen-spike is at revision 9, not 8 ... the agent leaves it alone" |
| A: postgres-latency, restart postgres-proxy, approve-all | approval needs the token; recovery verified | approval: 401 without the token, 401 with a wrong one, 200 with it, `approved_by: live-check`. The restart ran at 22:34:06, but **recovery was declared failed at 22:34:56** and escalated |
| B: postgres-latency, restart pricing-api (wrong), auto-tier1 | runs without approval; recovery fails; escalated | as expected, but on old code (see below) |
| D: RBAC of this branch's chart | the agent may patch every target, nothing else | as expected; the comparison with main's chart failed in the script (fixed for run 2) |

**The bug.** postgres-latency paged on `OrderApiErrors` at 22:34:00 while `OrderApiSlow`, a second
symptom of the same fault, was still pending (Prometheus: pending 22:33:00, firing 22:35:00). The
recovery check only treated *firing* pages as already known, so when `OrderApiSlow` fired, it
counted it as a new page caused by the fix, and failed a recovery that was in fact under way.
Fixed in `0d36daa`: pages pending at incident open count as known. A regression test reproduces
the sequence. Listed as item 20 in [`found-live.md`](../../found-live.md).

## Run 2: on the fixed code

[`run-2/`](run-2/)

| scenario | result |
|---|---|
| D: RBAC, this branch vs main | this branch: `patch deployments/postgres-proxy` **yes**; main: **no** (the gap behind the fix). Both: no to `patch statefulsets/postgres`, `delete deployments/ledger-service`, `get secrets`, `patch deployments/events-entity-operator` |
| A: right fix, approve-all | page 22:45:58; approval 401 / 401 / 200, `approved_by: live-check`; restart executed 22:46:01; **recovery verified 22:48:12**; nothing rolled back |
| B: wrong fix, auto-tier1 | page 22:49:43; the policy allowed tier 1 without approval; restart of pricing-api executed 22:50:00; at 22:50:15 a **new** page fired, `SettlementDeadLetters` (restarting a healthy pricing-api broke settlement), so recovery failed at once; a restart has nothing to undo, so the agent escalated (`action.rollback_skipped`) instead of "undoing" it |

The first attempt at B in run 2 could not inject: A's revert had just restarted postgres-proxy and
its API was not answering yet. The script now retries injection; the retry is in `run.log`.

Every fault was reverted after its scenario (faults reset, postgres-proxy restarted), and the
RBAC objects the check applied were deleted.
