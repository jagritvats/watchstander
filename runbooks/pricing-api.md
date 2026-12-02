---
id: RB-pricing
kind: runbook
title: pricing-api slow or failing
date: 2026-11-05
applies_to: pricing-api >= 2026.10 (port 8000)
---
pricing-api serves FX rates on port 8000 and caches them in Redis through redis-proxy.
1. Latency and errors: pricing_request_duration_seconds, pricing_cache_lookups_total by result.
2. Cache: a rising share of cache errors or timeouts means the Redis path is slow or down. The
   API falls back to computing rates, but only after waiting out the Redis timeout (1.5 s).
3. Redis itself (redis-primary) can be healthy while the path to it (redis-proxy) is slow.
4. Restarting pricing-api does not fix a slow cache path.
