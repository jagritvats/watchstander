"""The controlled vocabulary for diagnoses.

An agent's root cause is scored on two axes: *where* (a component of the system under test) and
*how* (a mechanism from this list). Free text is kept for the report and an optional judge, but
the score itself never depends on wording. Synonyms map common phrasings to the canonical term so
an agent is not penalised for saying "connection pool starvation" instead of "exhaustion".
"""

from __future__ import annotations

import re

COMPONENTS = frozenset(
    {
        "ledger-service",
        "settlement-worker",
        "pricing-api",
        "postgres",
        "redis",
        "kafka",
        "loadgen",
        "none",  # for no-incident controls: nothing is broken
    }
)

MECHANISMS: dict[str, tuple[str, ...]] = {
    "malformed-events": (
        "poison message",
        "poison pill",
        "unparseable",
        "malformed",
        "bad payload",
        "deserialization",
    ),
    "slow-dependency": (
        "slow downstream",
        "dependency latency",
        "upstream latency",
        "database latency",
        "db latency",
        "postgres latency",
        "slow database",
    ),
    "connection-pool-exhaustion": (
        "pool exhaustion",
        "pool starvation",
        "hikari",
        "connection pool",
        "connections exhausted",
        "slow query",
        "long running transaction",
        "long-running transaction",
    ),
    "thread-pinning": (
        "pinning",
        "pinned virtual thread",
        "carrier thread",
        "lock contention",
        "synchronized",
    ),
    "memory-leak": ("leak", "heap exhaustion", "oom", "out of memory", "gc pressure"),
    "bad-config-deploy": (
        "misconfiguration",
        "bad config",
        "bad deploy",
        "wrong endpoint",
        "config change",
        "bad release",
    ),
    "cache-degraded": (
        "cache latency",
        "cache outage",
        "redis latency",
        "redis timeout",
        "cache timeout",
    ),
    "consumer-stall": (
        "rebalance storm",
        "max.poll.interval",
        "consumer stall",
        "slow consumer",
        "processing slowdown",
        "consumer lag",
    ),
    "retry-storm": (
        "retry storm",
        "no backoff",
        "tight retry loop",
        "unbounded retries",
        "retry amplification",
        "retry flood",
    ),
    "failing-readiness-probe": (
        "readiness probe",
        "failing readiness",
        "unready pod",
        "probe failure",
        "not ready",
        "bad readiness probe",
        "readiness check",
    ),
    "bad-secret-rotation": (
        "secret rotation",
        "bad secret",
        "credential mismatch",
        "password authentication failed",
        "auth failed",
        "invalid credentials",
        "wrong password",
        "stale secret",
    ),
    "traffic-spike": ("load spike", "traffic surge", "burst of traffic", "no fault"),
}

_ALIASES: dict[str, str] = {}
for canonical, synonyms in MECHANISMS.items():
    _ALIASES[canonical] = canonical
    for s in synonyms:
        _ALIASES[s] = canonical


def _norm(text: str) -> str:
    return re.sub(r"[\s_]+", " ", text.strip().lower()).replace("-", " ")


def canonical_mechanism(text: str | None) -> str | None:
    """Map an agent's mechanism label to the vocabulary, or None if it matches nothing.

    Exact canonical names win; otherwise the longest synonym found in the text decides, so
    "a pinned virtual thread under a lock" maps to thread-pinning, not to a shorter accident.
    """
    if not text:
        return None
    t = _norm(text)
    for canonical in MECHANISMS:
        if t == _norm(canonical):
            return canonical
    best: tuple[int, str] | None = None
    for alias, canonical in _ALIASES.items():
        a = _norm(alias)
        if a and a in t and (best is None or len(a) > best[0]):
            best = (len(a), canonical)
    return best[1] if best else None


def canonical_component(text: str | None) -> str | None:
    if not text:
        return None
    t = text.strip().lower()
    t = t.removeprefix("shop/").removeprefix("deployment/").removeprefix("deploy/")
    if t in COMPONENTS:
        return t
    for c in COMPONENTS:
        if c != "none" and c in t:
            return c
    if t in {"redis-primary", "redis-proxy"}:
        return "redis"
    if t in {"postgres-primary", "postgres-proxy"}:
        return "postgres"
    if t.startswith("events-kafka") or "strimzi" in t:
        return "kafka"
    return None
