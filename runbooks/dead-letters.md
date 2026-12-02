---
id: RB-dead-letters
kind: runbook
title: SettlementDeadLetters - events landing in orders.placed-dlt
date: 2026-09-18
applies_to: settlement-worker
---
Events go to orders.placed-dlt after 4 attempts, or straight away when they cannot be parsed.
1. Why are they failing? pod_logs settlement-worker grep "dead-letter" shows the reason per event.
2. Unparseable events point at the producer (ledger-service) and its last deploy.
3. Timeouts or 5xx from pricing-api point downstream: check pricing-api latency and what it
   depends on (Redis cache).
4. Once the cause is fixed, dead-lettered events can be replayed (replay-dlq). Do not purge the
   DLT: it is the only copy of those orders' settlement work.
