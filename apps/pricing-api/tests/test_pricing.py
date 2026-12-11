import random

import fakeredis
import pytest
import redis.asyncio as aioredis
from fastapi.testclient import TestClient
from pricing_api.app import compute_rate, create_app, log_startup_notice
from pricing_api.faults import FaultRegistry

TOKEN = "t0ken"


class BrokenRedis:
    """Stands in for a Redis that times out on every call."""

    async def get(self, key):
        raise aioredis.TimeoutError("timed out")

    async def set(self, *a, **kw):
        raise aioredis.TimeoutError("timed out")


def make_client(redis_client=None, *, enabled=True, sleeps=None):
    redis_client = redis_client or fakeredis.FakeAsyncRedis()
    faults = FaultRegistry()

    async def fake_sleep(seconds):
        if sleeps is not None:
            sleeps.append(seconds)

    app = create_app(
        redis_client,
        faults,
        faults_enabled=enabled,
        faults_token=TOKEN,
        sleep=fake_sleep,
        rng=random.Random(7),
    )
    return TestClient(app), faults


def test_rate_is_computed_then_served_from_cache():
    client, _ = make_client()
    first = client.get("/fx", params={"base": "usd"}).json()
    second = client.get("/fx", params={"base": "USD"}).json()
    assert first == {"base": "USD", "quote": "INR", "rate": "84.250000", "cached": False}
    assert second["cached"] is True
    assert second["rate"] == first["rate"]


def test_cache_outage_degrades_to_computed_rates_not_errors():
    client, _ = make_client(BrokenRedis())
    response = client.get("/fx", params={"base": "EUR"})
    assert response.status_code == 200
    assert response.json()["cached"] is False


def test_unknown_currency_is_404():
    client, _ = make_client()
    assert client.get("/fx", params={"base": "XYZ"}).status_code == 404


def test_cross_rate_is_exact_to_six_places():
    assert str(compute_rate("GBP", "USD")) == "1.262908"


@pytest.mark.parametrize("enabled,token", [(False, TOKEN), (True, "wrong"), (True, None)])
def test_locked_panel_answers_404(enabled, token):
    client, faults = make_client(enabled=enabled)
    headers = {"X-Fault-Token": token} if token else {}
    assert client.post("/admin/faults/LATENCY?intensity=500", headers=headers).status_code == 404
    assert faults.snapshot() == {}


def test_latency_fault_delays_and_reset_clears_it():
    sleeps = []
    client, faults = make_client(sleeps=sleeps)
    headers = {"X-Fault-Token": TOKEN}
    assert client.post("/admin/faults/LATENCY?intensity=750", headers=headers).status_code == 204
    client.get("/fx", params={"base": "USD"})
    assert sleeps == [0.75]
    assert client.delete("/admin/faults", headers=headers).status_code == 204
    assert faults.snapshot() == {}


def test_error_fault_fails_roughly_its_share_of_requests():
    client, _ = make_client()
    client.post("/admin/faults/ERRORS?intensity=50", headers={"X-Fault-Token": TOKEN})
    statuses = [client.get("/fx", params={"base": "USD"}).status_code for _ in range(200)]
    failures = statuses.count(500)
    assert 70 < failures < 130


def test_unknown_fault_is_a_bad_request():
    client, _ = make_client()
    assert client.post("/admin/faults/TYPO", headers={"X-Fault-Token": TOKEN}).status_code == 400


def test_panel_requests_leave_no_metrics_and_no_access_log_lines():
    import logging

    import uvicorn

    client, _ = make_client()
    # uvicorn applies its own logging config at startup; the filter must survive it.
    uvicorn.Config(client.app)
    access = logging.getLogger("uvicorn.access")
    seen = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(record.getMessage())
    access.addHandler(handler)
    try:
        for path in ("/admin/faults/LATENCY?intensity=5", "/fx?base=USD"):
            access.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "POST", path, "1.1", 204)
    finally:
        access.removeHandler(handler)
    assert len(seen) == 1 and "/fx" in seen[0]

    client.post("/admin/faults/LATENCY", params={"intensity": 5}, headers={"X-Fault-Token": TOKEN})
    client.get("/fx", params={"base": "USD"})
    metrics = client.get("/metrics").text
    assert "/admin" not in metrics and 'route="/fx"' in metrics


def test_a_startup_notice_is_logged_once_as_a_warning(caplog):
    with caplog.at_level("WARNING", logger="pricing_api"):
        log_startup_notice({"STARTUP_NOTICE": "  maintenance window at 02:00 UTC "})
        log_startup_notice({})
        log_startup_notice({"STARTUP_NOTICE": "   "})
    assert [r.getMessage() for r in caplog.records] == [
        "startup notice: maintenance window at 02:00 UTC"
    ]
