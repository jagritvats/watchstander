---
id: RB-ledger-errors
kind: runbook
title: OrderApiErrors / OrderApiSlow - ledger-service failing or slow
date: 2026-10-02
applies_to: ledger-service, all builds
---
1. Scope it: error rate and p95 latency on POST /orders (http_server_requests_seconds_*).
2. Is the pod healthy? Restarts, readiness, last termination reason (k8s_describe pod).
3. Database: Hikari pool (hikaricp_connections_active / _pending / _timeout_total) and query
   time. Pending connections with an idle database point at the application holding
   connections, not at Postgres.
4. Did something change? deploy_history ledger-service. A rollout shortly before onset is the
   first suspect; roll it back before deeper digging if the timing matches.
5. JVM: heap (jvm_memory_used_bytes), GC pauses, threads. Repeated OOM restarts mean a leak or
   an undersized limit; check whether heap climbs steadily between restarts.
Escalate to the database owner only with evidence that Postgres itself is slow.
