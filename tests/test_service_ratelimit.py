"""HW4 step 1: per-key rate limit (atomic INCR+EXPIRE, 429 + Retry-After) and the daily token budget."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import fakeredis
import pytest
import redis.exceptions as redis_exc

from src.service import ratelimit
from src.service.models import FakeAsyncClient
from tests.service_helpers import KEY_DATA, KEY_SECURITY, make_client, make_settings

H = {"X-API-Key": KEY_SECURITY}


def ask(c, i=0, key=KEY_SECURITY):
    return c.post("/ask", json={"question": f"distinct question {i}"}, headers={"X-API-Key": key})


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ------------------------------------------------------------------ request rate

def test_over_the_limit_is_429_with_retry_after():
    with make_client(make_settings(rate_limit_requests=3, rate_limit_window_seconds=60)) as c:
        codes = [ask(c, i).status_code for i in range(5)]
        r = ask(c, 99)
    assert codes == [200, 200, 200, 429, 429]
    assert r.status_code == 429
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert "rate limit" in r.json()["detail"]


def test_the_limit_is_per_key():
    with make_client(make_settings(rate_limit_requests=1)) as c:
        assert ask(c, 1).status_code == 200
        assert ask(c, 2).status_code == 429
        assert ask(c, 3, key=KEY_DATA).status_code == 200           # another key has its own window


def test_the_window_expires():
    with make_client(make_settings(rate_limit_requests=1, rate_limit_window_seconds=1)) as c:
        assert ask(c, 1).status_code == 200
        assert ask(c, 2).status_code == 429
        time.sleep(1.2)
        assert ask(c, 3).status_code == 200


def test_cache_hits_and_other_endpoints_count_against_the_request_limit():
    with make_client(make_settings(rate_limit_requests=2)) as c:
        assert ask(c, 1).status_code == 200
        assert ask(c, 1).json()["cache"] == "hit"
        assert ask(c, 1).status_code == 429


def test_unauthenticated_and_invalid_requests_do_not_consume_the_limit():
    with make_client(make_settings(rate_limit_requests=1)) as c:
        for _ in range(5):
            assert c.post("/ask", json={"question": "x"}).status_code == 401
            assert c.post("/ask", json={}, headers=H).status_code == 422
        assert ask(c, 1).status_code == 200


@pytest.mark.anyio
async def test_the_counter_is_atomic_under_concurrency():
    """50 concurrent checks against a limit of 10: exactly 10 may pass. A read-then-write counter lets more through."""
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    results = await asyncio.gather(*[ratelimit.check_rate(r, "k1", 10, 60) for _ in range(50)])
    assert sum(d.allowed for d in results) == 10
    await r.aclose()


@pytest.mark.anyio
async def test_the_counter_always_has_an_expiry():
    """A counter without a TTL would block a key forever."""
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    for _ in range(5):
        await ratelimit.check_rate(r, "k1", 3, 30)
    ttl = await r.ttl("rl:k1")
    assert 0 < ttl <= 30
    await r.set("rl:k2", 7)                                           # a stray key without a TTL...
    assert (await ratelimit.check_rate(r, "k2", 3, 30)).allowed is False
    assert await r.ttl("rl:k2") > 0                                   # ...gets one on the next hit
    await r.aclose()


# ------------------------------------------------------------------ daily token budget

def test_daily_budget_stops_at_the_limit_and_counts_actual_tokens():
    # the fake model reports 10 + 10 tokens per answer: a budget of 60 allows 3 answers, then 429
    with make_client(make_settings(daily_token_budget=60, rate_limit_requests=100)) as c:
        codes = [ask(c, i).status_code for i in range(5)]
        r = ask(c, 50)
        used = c.portal.call(ratelimit.used_today, c.app.state.redis, c.app.state.settings.api_keys and
                             next(iter(c.app.state.settings.api_keys.values())).key_id)
    assert codes == [200, 200, 200, 429, 429]
    assert used == 60
    assert "budget" in r.json()["detail"]
    assert 1 <= int(r.headers["retry-after"]) <= 86400


def test_budget_is_per_key_and_cache_hits_are_free():
    with make_client(make_settings(daily_token_budget=20, rate_limit_requests=100)) as c:
        assert ask(c, 1).status_code == 200                           # 20 tokens: the budget is now used up
        assert ask(c, 2).status_code == 429
        assert ask(c, 3, key=KEY_DATA).status_code == 200             # another key
    with make_client(make_settings(daily_token_budget=25, rate_limit_requests=100)) as c:
        assert ask(c, 1).status_code == 200
        assert ask(c, 1).json()["cache"] == "hit"                     # a hit spends no tokens...
        assert ask(c, 1).json()["cache"] == "hit"
        assert ask(c, 2).status_code == 200                           # ...so the budget (20 of 25 used) still lets one more in


def test_a_refused_request_is_not_charged_and_costs_no_model_call():
    model = FakeAsyncClient()
    with make_client(make_settings(daily_token_budget=20, rate_limit_requests=100), model_client=model) as c:
        ask(c, 1)
        calls = model.calls
        for i in range(3):
            assert ask(c, 10 + i).status_code == 429
    assert model.calls == calls


def test_retry_after_for_the_budget_points_to_the_next_utc_midnight():
    assert ratelimit.seconds_until_utc_midnight(datetime(2026, 12, 8, 23, 59, 0, tzinfo=timezone.utc)) == 60
    assert ratelimit.seconds_until_utc_midnight(datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc)) == 86400


@pytest.mark.anyio
async def test_budget_day_rolls_over():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    day1 = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    day2 = datetime(2026, 12, 9, 0, 1, tzinfo=timezone.utc)
    await ratelimit.add_usage(r, "k", 100, now=day1)
    assert (await ratelimit.check_budget(r, "k", 100, now=day1)).allowed is False
    assert (await ratelimit.check_budget(r, "k", 100, now=day2)).allowed is True
    await r.aclose()


# ------------------------------------------------------------------ Redis down: refuse, do not run unmetered

class _DeadRedis:
    async def ping(self):
        raise ConnectionError("down")

    def pipeline(self, *a, **k):
        raise redis_exc.ConnectionError("down")

    async def get(self, *a, **k):
        raise redis_exc.ConnectionError("down")

    async def scan_iter(self, *a, **k):
        raise redis_exc.ConnectionError("down")
        yield  # pragma: no cover

    async def aclose(self):
        return None


def test_when_redis_is_down_the_service_answers_503_instead_of_running_unmetered():
    model = FakeAsyncClient()
    with make_client(redis_factory=lambda url: _DeadRedis(), model_client=model) as c:
        r = ask(c, 1)
        assert c.get("/health").status_code == 503
    assert r.status_code == 503 and "retry-after" in r.headers
    assert model.calls == 0                                           # no model call, so no unmetered spend


@pytest.mark.anyio
async def test_incr_and_expire_run_inside_one_transaction():
    """A crash between INCR and EXPIRE would leave a counter that never expires. Atomicity of two separate commands
    cannot be observed from the outside, so assert how the commands are sent: one MULTI/EXEC pipeline."""
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    seen = []
    real = r.pipeline

    def spy(*args, **kwargs):
        pipe = real(*args, **kwargs)
        seen.append({"transaction": kwargs.get("transaction", True), "commands": pipe.command_stack})
        return pipe

    r.pipeline = spy
    await ratelimit.check_rate(r, "k", 5, 60)
    assert len(seen) == 1 and seen[0]["transaction"] is True
    await r.aclose()
