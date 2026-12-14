"""Per API key: a request rate limit and a daily token budget, both in Redis.

Rate limit: fixed window. `INCR` and `EXPIRE ... NX` and `TTL` run in ONE MULTI/EXEC transaction, so a crash
between them cannot leave a counter without an expiry (which would block the key forever), and two concurrent
requests cannot both see "count = 0". Over the limit -> 429 with `Retry-After` = the TTL of the window.

Budget: tokens per key per UTC day (works for every profile; dollars would be 0 for Ollama). The check happens
BEFORE the model is called and the ACTUAL tokens from `usage` are added AFTER, so concurrent requests can overshoot
the budget by at most (concurrency x the per-request token cap of 40,000). It is a spending guard, not an exact meter.

If Redis is unreachable these functions raise `StoreUnavailable` and the API answers 503: without the counters the
spending guard is gone, so the service refuses work instead of running unmetered (the cache fails open, this fails closed).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import redis.exceptions as redis_exc


class StoreUnavailable(Exception):
    """Redis could not be reached; the caller maps this to HTTP 503."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int = 0        # seconds; meaningful when not allowed


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    now = now or _utc_now()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((midnight - now).total_seconds()))


async def check_rate(redis, key_id: str, limit: int, window_seconds: int) -> Decision:
    key = f"rl:{key_id}"
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, window_seconds, nx=True)       # only when the key has no expiry yet
            pipe.ttl(key)
            count, _, ttl = await pipe.execute()
    except (redis_exc.RedisError, OSError, TimeoutError) as e:
        raise StoreUnavailable(str(e)) from e
    if count > limit:
        return Decision(False, retry_after=max(1, int(ttl)) if ttl and ttl > 0 else window_seconds)
    return Decision(True)


def _budget_key(key_id: str, now: datetime) -> str:
    return f"budget:{key_id}:{now:%Y%m%d}"


async def check_budget(redis, key_id: str, daily_tokens: int, now: datetime | None = None) -> Decision:
    now = now or _utc_now()
    try:
        used = int(await redis.get(_budget_key(key_id, now)) or 0)
    except (redis_exc.RedisError, OSError, TimeoutError) as e:
        raise StoreUnavailable(str(e)) from e
    if used >= daily_tokens:
        return Decision(False, retry_after=seconds_until_utc_midnight(now))
    return Decision(True)


async def add_usage(redis, key_id: str, tokens: int, now: datetime | None = None) -> int:
    """Adds the tokens of one request; returns today's total for the key (the metrics alert reads it)."""
    if tokens <= 0:
        return await used_today(redis, key_id, now)
    now = now or _utc_now()
    key = _budget_key(key_id, now)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, tokens)
            pipe.expire(key, 2 * 86400)                       # the key is per day; keep it a little longer than that
            total, _ = await pipe.execute()
        return int(total)
    except (redis_exc.RedisError, OSError, TimeoutError) as e:
        raise StoreUnavailable(str(e)) from e


async def used_today(redis, key_id: str, now: datetime | None = None) -> int:
    try:
        return int(await redis.get(_budget_key(key_id, now or _utc_now())) or 0)
    except (redis_exc.RedisError, OSError, TimeoutError) as e:
        raise StoreUnavailable(str(e)) from e
