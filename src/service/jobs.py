"""Background jobs (hm4_plan D1): `POST /jobs` -> 202 + job_id, `GET /jobs/{id}` -> status.

Why `BackgroundTasks` and not a queue with a worker (decision for the README): one process, one job type, and one
more compose service (broker + worker) was not worth it for this course part. The price is stated openly: a job
lives in the API process, so a restart KILLS running jobs. Nothing is silently lost: the state is in Redis, and on
startup every job still `queued` or `running` is marked `failed` with "interrupted by a server restart".

The job id is 128 random bits (unguessable) and a job can only be read with the API key that created it; any
other key gets the same 404 as for an id that does not exist.
"""

from __future__ import annotations

import re
import time
import uuid

from src.service.ratelimit import StoreUnavailable

import redis.exceptions as redis_exc

PREFIX = "job:"
TTL_SECONDS = 24 * 3600
ID_RE = re.compile(r"^[0-9a-f]{32}$")
QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
INTERRUPTED = "interrupted by a server restart; submit the job again"


def _key(job_id: str) -> str:
    return PREFIX + job_id


async def _guard(coro):
    try:
        return await coro
    except (redis_exc.RedisError, OSError, TimeoutError) as e:
        raise StoreUnavailable(str(e)) from e


async def create(redis, owner: str) -> str:
    job_id = uuid.uuid4().hex
    await _guard(redis.hset(_key(job_id), mapping={"owner": owner, "status": QUEUED,
                                                   "created_at": f"{time.time():.3f}"}))
    await _guard(redis.expire(_key(job_id), TTL_SECONDS))
    return job_id


async def update(redis, job_id: str, **fields: str) -> None:
    await _guard(redis.hset(_key(job_id), mapping=fields))


async def load(redis, job_id: str, owner: str) -> dict | None:
    """None when the id is malformed, unknown, expired, or belongs to another key (all look the same)."""
    if not ID_RE.match(job_id):
        return None
    data = await _guard(redis.hgetall(_key(job_id)))
    if not data or data.get("owner") != owner:
        return None
    return data


async def mark_interrupted(redis) -> int:
    """Startup: nothing is running yet, so every queued/running job is an orphan of the previous process."""
    n = 0
    async for key in redis.scan_iter(match=PREFIX + "*", count=200):
        status = await redis.hget(key, "status")
        if status in (QUEUED, RUNNING):
            await redis.hset(key, mapping={"status": FAILED, "error": INTERRUPTED,
                                           "finished_at": f"{time.time():.3f}"})
            n += 1
    return n
