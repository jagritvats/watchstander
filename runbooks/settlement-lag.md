---
id: RB-settlement-lag
kind: runbook
title: SettlementLagGrowing / SettlementFallingBehind - worker not keeping up
date: 2026-09-18
applies_to: settlement-worker, consumer group settlement
---
1. Lag per partition: kafka_consumergroup_lag{consumergroup="settlement"}. All partitions or one?
2. Is the worker consuming at all? settlement_orders_settled_total rate, and rebalance messages
   in pod_logs (members leaving and rejoining the group repeatedly = rebalance storm).
3. Downstream: pricing-api latency and errors; the worker calls it for every non-INR order with
   a 2 s timeout.
4. Did something change? deploy_history settlement-worker and pricing-api.
5. Scaling: orders.placed has 3 partitions and the worker runs 3 consumers. More replicas do not
   add throughput.
Never reset offsets or delete topics to clear lag: that loses settlements.
