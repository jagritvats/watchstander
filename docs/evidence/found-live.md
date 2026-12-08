# Problems found only by running it

Every item below passed the offline test suite and failed on a live run: items 1-19 on the first
live runs (k3d, then EKS, then the first GitHub Actions run) on 2026-12-02 and 03, item 20 on the
live check of the agent fixes on 2026-12-07, item 21 on the live check of the recovery
changes on 2026-12-08. Each one is listed as what was seen, why, and the fix.

| # | What was seen | Cause | Fix |
|---|---|---|---|
| 1 | Every fault injection through the panel answered HTTP 500 | `fault-kit` is a plain library, so it was compiled without `-parameters`; Spring could not bind the unnamed `@PathVariable`/`@RequestParam` | Named the parameters; every module now compiles with `-parameters` (`49d7148`) |
| 2 | No Alertmanager pod at all; alerts fired in Prometheus but went nowhere | The chart's default sub-route sends Watchdog to a `"null"` receiver, which our receiver list replaced; the operator rejected the whole config | Cleared the default sub-routes (`b78c6d5`) |
| 3 | The load generator crash-looped, so the system had no traffic | k6 2.x removed `--no-summary` | `--summary-mode=disabled` (`b78c6d5`) |
| 4 | `helm upgrade` of the shop chart was refused | Server-side apply cannot switch a Deployment to `Recreate` (the defaulted `rollingUpdate` stays), and a StatefulSet's `serviceName` is immutable | Deleted the objects once (the Postgres volume kept); written down in the repo notes (`b78c6d5`) |
| 5 | A fault's injection failed with "connection refused" | k3d maps host ports only when a cluster is created; the new `postgres-proxy` port came later | `k3d cluster edit --port-add`; written down (`852ea69`) |
| 6 | The no-incident control never paged | Measured: the settlement worker keeps pace at 520 orders/s and API latency stays flat, so no laptop-sized spike builds lag | The control now pages on a capacity alert (`OrderTrafficSurge`); the right answer is still to change nothing (`852ea69`) |
| 7 | After a rollback, `PodRestarting` kept paging for ten minutes | The rule counted restarts of pods that no longer existed | Only pods that still exist are counted (`852ea69`) |
| 8 | The pricing latency panel read in minutes; the heap panel had an unlabelled series | Cache lookups per second shared the seconds axis; the Kafka broker's JVM has no `application` label | Cache rates on their own right axis; broker excluded |
| 9 | The new Kafka read tool could not work inside the cluster | It uses `kubectl exec`, which the agent's RBAC rightly does not grant | The in-cluster image turns those tools off; lag and offsets still come from Prometheus (`49d7148`) |
| 10 | The oracle (a scripted perfect agent) scored 0.88 on `pricing-readiness-failing`: "new alerts after acting: OrderApiErrors" | The previous fault's fix restarted `postgres-proxy`; the old pod was still shutting down when the bench judged the system quiet, and when it exited at 14:54:23 it broke every ledger DB connection 30 s into the next fault | "Quiet" now also requires no terminating pods and no rollout in progress (`7428c1c`) |
| 11 | Tempo on EKS kept restarting; no traces | OOM-killed at 512Mi by the start-up trace burst (on k3d it idles near 60Mi) | EKS overlay gives it 1Gi (`81cd674`) |
| 12 | CI: `./gradlew: Permission denied` in the JVM job and the k3d smoke test | The public export is extracted on Windows, which drops executable bits | The export copies them from the source tree (`1b47e2f`) |
| 13 | CI only: four CLI tests failed | Under `GITHUB_ACTIONS` Typer forces colour, so error text arrived split by escape codes | A root `conftest.py` turns forced colour off for tests (`1b47e2f`) |
| 14 | CI only: checkov flagged the AZ lookup and module pins | The subnets followed "the first two available zones", which can change; modules used `~>` ranges | Named zones; exact module versions; the git-hash rule skipped with its reason (`1b47e2f`) |
| 15 | CI only: the settlement integration tests sometimes hung after passing, until the job was killed | A thread dump showed a shutdown deadlock: closing the Kafka producer waited for a Kafka client lock held by a listener's virtual thread (Java 21 pins virtual threads inside `synchronized`). A real pod could stall on shutdown the same way | The worker runs on platform threads; containers outlive the Spring context; the JVM job has test timeouts and dumps threads if it runs long |
| 16 | CI only: the k3d smoke test timed out waiting for Kafka | The runner's disk filled up; kubelet reported ephemeral-storage pressure and evicted every pod | Unused runner toolchains removed before the build; free space logged |
| 17 | CI only: every app pod in `ImagePullBackOff` | `k3d image import` lost its tarball in its helper node but still printed "Successfully imported" | Direct import into the node, checked with `crictl`, retried |
| 18 | After a Docker restart, a day of incident history was gone, and with it the chance to screenshot those incidents | Prometheus and Tempo kept their data on the pod's scratch disk (`emptyDir`) | Both keep their data on volumes (`kube-prometheus-stack.yaml`, `tempo.yaml`) |
| 19 | Tempo crash-looped on k3d after that restart | Every service starting at once sent the same trace burst that OOM-killed it on EKS (item 11), at its 512Mi limit | 1Gi limit locally as well |
| 20 | 2026-12-07, live check of the agent fixes: the right fix for postgres-latency (restart postgres-proxy) was declared a failed recovery 50 s after it ran | The page was `OrderApiErrors`; `OrderApiSlow`, a second symptom of the same fault, was still pending. The recovery check knew only the pages already *firing*, so when `OrderApiSlow` fired it was taken for a new page caused by the fix | Pages pending at incident open count as known; a regression test replays the sequence. On the fixed code, the same incident's recovery was verified ([`runs/2026-12-07-agent-fixes/`](runs/2026-12-07-agent-fixes/)) (`0d36daa`) |
| 21 | 2026-12-08, a question about the verify step, then a live check: after the *right* fix, `SettlementDeadLetters` kept paging for 285.8 s and the postgres-latency page for 125.7 s | The recovery check waited a fixed 120 s, so it would have undone the right rollback (redeploying the bad config) and escalated the right restart. The benchmark never ran this check, and the 2026-12-07 live check used 420 s | Progress-aware recovery: per-alert signals, hold before recovered, undo only on harm; both recovered live ([`runs/2026-12-08-recovery/`](runs/2026-12-08-recovery/), [`audit-2026-12-08.md`](audit-2026-12-08.md)) (`ccd67d5`, `4c8c5ec`) |

Numbers behind item 6, from Prometheus during a three-minute 500/s burst:

| t | orders/s | settled/s | lag | p95 |
|---|---|---|---|---|
| 30 s | 262 | 339 | 6 | 0.01 s |
| 60 s | 315 | 257 | 1 | 2.89 s |
| 120 s | 520 | 520 | 3 | 0.01 s |
| 180 s | 520 | 520 | 4 | 0.00 s |
