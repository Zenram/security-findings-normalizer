"""HW4 step 1: background jobs (`POST /jobs`, `GET /jobs/{id}`) and restart marking."""

from __future__ import annotations

import json
import time

import fakeredis

from src.agent.llm import ModelCallError
from src.service import jobs
from src.service.models import FakeAsyncClient
from tests.service_helpers import KEY_DATA, KEY_SECURITY, make_client, make_settings

H = {"Authorization": f"Bearer {KEY_SECURITY}"}
Q = {"question": "What do the standards say about least privilege?"}


# ------------------------------------------------------------------ jobs

def create(c, payload=Q, headers=H):
    return c.post("/jobs", json=payload, headers=headers)


def wait_done(c, job_id, headers=H, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        body = c.get(f"/jobs/{job_id}", headers=headers).json()
        if body["status"] in ("done", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_job_is_accepted_with_202_and_finishes_with_a_result():
    with make_client() as c:
        r = create(c)
        assert r.status_code == 202
        body = r.json()
        assert len(body["job_id"]) == 32 and body["status"] == "queued" and body["status_url"] == f"/jobs/{body['job_id']}"
        final = wait_done(c, body["job_id"])
    assert final["status"] == "done" and final["result"]["stop"] == "answered"
    assert final["finished_at"] >= final["created_at"] and final["error"] is None


def test_job_ids_are_unguessable_and_scoped_to_the_creating_key():
    with make_client() as c:
        a, b = create(c).json()["job_id"], create(c).json()["job_id"]
        assert a != b
        assert c.get(f"/jobs/{a}", headers=H).status_code == 200
        assert c.get(f"/jobs/{a}", headers={"Authorization": f"Bearer {KEY_DATA}"}).status_code == 404     # exists, but not yours
        assert c.get("/jobs/" + "0" * 32, headers=H).status_code == 404                   # does not exist
        assert c.get("/jobs/not-an-id", headers=H).status_code == 404
        assert c.get(f"/jobs/{a}").status_code == 401
        assert c.post("/jobs", json=Q).status_code == 401
        assert create(c, payload={"question": ""}).status_code == 422


def test_job_with_a_failing_provider_ends_failed_without_leaking_details():
    class Down(FakeAsyncClient):
        async def chat(self, messages, tools, timeout):
            raise ModelCallError("unavailable", "secret provider detail")

    with make_client(model_client=Down()) as c:
        final = wait_done(c, create(c).json()["job_id"])
    assert final["status"] == "failed" and final["result"] is None
    assert "secret provider detail" not in json.dumps(final)


def test_job_uses_the_rate_limit_and_the_budget_but_not_the_cache():
    model = FakeAsyncClient()
    with make_client(make_settings(rate_limit_requests=3), model_client=model) as c:
        for _ in range(2):
            wait_done(c, create(c).json()["job_id"])
        assert model.calls == 2                                     # same question twice: a job never reads the cache
        assert c.portal.call(c.app.state.redis.keys, "ans:*") == []  # and never writes it
        assert create(c).status_code == 202
        assert create(c).status_code == 429


def test_restart_marks_unfinished_jobs_as_failed_instead_of_losing_them():
    server = fakeredis.FakeServer()
    factory = lambda url: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)    # noqa: E731
    with make_client(redis_factory=factory) as c:                    # "process 1"
        owner = c.app.state.tokens.authenticate(KEY_SECURITY).key_id
        running = c.portal.call(jobs.create, c.app.state.redis, owner)
        c.portal.call(c.app.state.redis.hset, f"job:{running}", "status", "running")
        queued = c.portal.call(jobs.create, c.app.state.redis, owner)
        finished = create(c).json()["job_id"]
        wait_done(c, finished)
    with make_client(redis_factory=factory) as c:                    # "process 2": the server was restarted
        r_running = c.get(f"/jobs/{running}", headers=H).json()
        r_queued = c.get(f"/jobs/{queued}", headers=H).json()
        r_finished = c.get(f"/jobs/{finished}", headers=H).json()
    for r in (r_running, r_queued):
        assert r["status"] == "failed" and "restart" in r["error"] and r["finished_at"] is not None
    assert r_finished["status"] == "done"                            # a finished job is not touched


def test_jobs_expire():
    with make_client() as c:
        job_id = create(c).json()["job_id"]
        assert 0 < c.portal.call(c.app.state.redis.ttl, f"job:{job_id}") <= jobs.TTL_SECONDS
