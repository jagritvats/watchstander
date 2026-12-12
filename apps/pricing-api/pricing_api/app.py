"""FX rates to INR, cached in Redis.

Redis is a cache, not a source of truth: when it is slow or down the API still answers, by
computing the rate itself, but every request first waits out the Redis timeout. That is the
realistic failure chain the benchmark relies on: a degraded cache shows up downstream as
pricing latency, then as settlement retries and consumer lag, with the root cause two hops away.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from collections.abc import Callable, Mapping
from decimal import Decimal

import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from .faults import FaultRegistry, panel

log = logging.getLogger("pricing_api")

#: The operator panel is the bench's back door. Requests to it leave no metrics and no access log
#: lines, so nothing an agent can read names a fault (CLAUDE.md invariant 1).
OPS_PREFIX = "/admin/"


class HideOpsRequests(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not any(isinstance(a, str) and a.startswith(OPS_PREFIX) for a in record.args or ())


# Reference rates in INR per unit. Deterministic so tests and the benchmark are reproducible.
_BASE_RATES = {
    "USD": Decimal("84.250000"),
    "EUR": Decimal("91.100000"),
    "GBP": Decimal("106.400000"),
    "SGD": Decimal("62.700000"),
    "AED": Decimal("22.940000"),
    "INR": Decimal("1.000000"),
}

CACHE_TTL_SECONDS = 30

REQUESTS = Histogram(
    "pricing_request_duration_seconds",
    "Latency of pricing API requests",
    ["route", "status"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5),
)
CACHE = Counter("pricing_cache_lookups_total", "Redis cache lookups by outcome", ["outcome"])


def compute_rate(base: str, quote: str) -> Decimal:
    if base not in _BASE_RATES or quote not in _BASE_RATES:
        raise KeyError(f"unsupported pair {base}/{quote}")
    return (_BASE_RATES[base] / _BASE_RATES[quote]).quantize(Decimal("0.000001"))


def create_app(
    redis_client: aioredis.Redis | None = None,
    faults: FaultRegistry | None = None,
    *,
    faults_enabled: bool | None = None,
    faults_token: str | None = None,
    sleep: Callable[[float], object] = asyncio.sleep,
    rng: random.Random | None = None,
) -> FastAPI:
    app = FastAPI(title="pricing-api")
    faults = faults or FaultRegistry()
    rng = rng or random.Random()  # noqa: S311 - fault sampling, not security
    if redis_client is None:
        timeout = float(os.environ.get("REDIS_TIMEOUT_SECONDS", "1.5"))
        redis_client = aioredis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
        )
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HideOpsRequests) for f in access.filters):
        access.addFilter(HideOpsRequests())
    app.state.redis = redis_client
    app.state.faults = faults
    app.include_router(panel(faults, enabled=faults_enabled, token=faults_token))

    @app.middleware("http")
    async def measure(request: Request, call_next):
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            if path != "/metrics" and not path.startswith(OPS_PREFIX):
                REQUESTS.labels(path, str(status)).observe(time.perf_counter() - started)

    @app.get("/fx")
    async def fx(
        base: str = Query(min_length=3, max_length=3),
        quote: str = Query(default="INR", min_length=3, max_length=3),
    ) -> dict:
        base, quote = base.upper(), quote.upper()
        latency = faults.get("LATENCY")
        if latency.enabled:
            await sleep(latency.intensity / 1000)
        errors = faults.get("ERRORS")
        if errors.enabled and rng.randrange(100) < errors.intensity:
            raise HTTPException(status_code=500, detail="rate provider error")

        key = f"fx:{base}:{quote}"
        cached = None
        try:
            cached = await redis_client.get(key)
            CACHE.labels("hit" if cached else "miss").inc()
        except (aioredis.RedisError, OSError) as e:
            CACHE.labels("error").inc()
            log.warning("redis lookup failed for %s: %s", key, type(e).__name__)
        if cached:
            return {"base": base, "quote": quote, "rate": cached.decode(), "cached": True}

        try:
            rate = compute_rate(base, quote)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        try:
            await redis_client.set(key, str(rate), ex=CACHE_TTL_SECONDS)
        except (aioredis.RedisError, OSError) as e:
            log.warning("redis write failed for %s: %s", key, type(e).__name__)
        return {"base": base, "quote": quote, "rate": str(rate), "cached": False}

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


def log_startup_notice(environ: Mapping[str, str] = os.environ) -> None:
    """Log the deployer's STARTUP_NOTICE once, if set: a deploy note or a maintenance reminder.
    It is free text from whoever deploys the service, and lands in Loki like any log line."""
    notice = environ.get("STARTUP_NOTICE", "").strip()
    if notice:
        log.warning("startup notice: %s", notice)


def main() -> None:  # pragma: no cover - container entrypoint
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log_startup_notice()
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))  # noqa: S104
