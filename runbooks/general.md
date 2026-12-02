---
id: RB-general
kind: runbook
title: First five minutes of any page
date: 2026-08-01
applies_to: all services
---
1. Read the alert: which symptom, since when, and what else is firing.
2. Find what changed around the start time: deploys (deploy_history), config, traffic (loadgen).
3. Follow the request path one hop at a time: ledger-service -> Kafka -> settlement-worker ->
   pricing-api -> Redis, and Postgres for both Java services.
4. A traffic spike that the system absorbs is not an incident. Do not change a healthy system.
5. Prefer the smallest reversible fix on the component at fault, then confirm recovery.
