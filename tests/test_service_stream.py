"""HW4 step 1: SSE `/ask/stream` (stage events) and the bridge's cancel switch."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from contextlib import contextmanager

import fakeredis
import httpx
import pytest
import uvicorn

from src.agent.config import today
from src.agent.llm import ModelCallError
from src.service.deps import get_model
from src.service.models import AsyncOpenAICompatClient, BridgeChatModel, FakeAsyncClient, FakeBackupClient, Tier
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply
from tests.service_helpers import KEY_SECURITY, make_app, make_client, make_settings

H = {"Authorization": f"Bearer {KEY_SECURITY}"}
Q = {"question": "What do the standards say about least privilege?"}


def sse(c, payload=Q, headers=H):
    """-> (status, [(event, data), ...])"""
    with c.stream("POST", "/ask/stream", json=payload, headers=headers) as r:
        if r.status_code != 200:
            return r.status_code, []
        events, name = [], None
        for line in r.iter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                events.append((name, json.loads(line[6:])))
        assert r.headers["content-type"].startswith("text/event-stream")
        return r.status_code, events


def names(events):
    return [e for e, _ in events]


# ------------------------------------------------------------------ SSE

def test_stream_has_start_stage_events_answer_and_done_in_order():
    with make_client() as c:
        status, ev = sse(c)
    assert status == 200
    assert names(ev)[0] == "start" and names(ev)[-1] == "done" and names(ev)[-2] == "answer"
    stages = [d for e, d in ev if e == "stage"]
    assert {"stage": "model", "status": "start"} in stages
    assert any(s["stage"] == "model" and s["status"] == "end" and "ms" in s for s in stages)
    answer = dict(ev)["answer"]
    assert answer["stop"] == "answered" and answer["answer"].startswith("[fake model]")
    assert dict(ev)["start"]["trace_id"] == answer["trace_id"] == dict(ev)["done"]["trace_id"]


def test_stream_announces_tools_and_the_guard():
    ticket = {"finding_id": "aspm__ox_issues_active_sanitized__row3:0", "subject": "Patch OpenSSL on data_app_2",
              "description": "Upgrade the vulnerable OpenSSL package on data_app_2.", "priority": "high",
              "due_date": today(), "assignee_team": "Data"}
    script = lambda: ScriptedModel([reply(calls=[("search_corpus", {"query": "least privilege"})]),  # noqa: E731
                                    reply(calls=[("create_ticket_draft", ticket)]), reply(content="needs approval")])
    with make_client(retriever=FakeRetriever()) as c:
        c.app.dependency_overrides[get_model] = script
        status, ev = sse(c)
    stages = [d for e, d in ev if e == "stage"]
    assert {"stage": "tool", "name": "search_corpus", "status": "start"} in stages
    assert {"stage": "tool", "name": "search_corpus", "status": "end"} in stages
    assert {"stage": "guard", "status": "needs_confirmation", "tool": "create_ticket_draft"} in stages
    answer = dict(ev)["answer"]
    assert answer["stop"] == "awaiting_confirmation" and answer["pending_action"]["tool"] == "create_ticket_draft"


def test_stream_cache_hit_is_announced_and_calls_no_model():
    model = FakeAsyncClient()
    with make_client(model_client=model) as c:
        sse(c)
        _, ev = sse(c)
    assert {"stage": "cache", "status": "hit"} in [d for e, d in ev if e == "stage"]
    assert dict(ev)["answer"]["cache"] == "hit" and model.calls == 1


def test_errors_before_the_stream_keep_their_real_status():
    with make_client(make_settings(rate_limit_requests=1)) as c:
        assert sse(c, headers={})[0] == 401
        assert sse(c, payload={"question": ""})[0] == 422
        assert sse(c)[0] == 200
        assert sse(c)[0] == 429


def test_provider_failure_mid_stream_is_an_error_event_then_done():
    class Down(FakeAsyncClient):
        async def chat(self, messages, tools, timeout):
            raise ModelCallError("unavailable", "boom")

    with make_client(model_client=Down()) as c:
        status, ev = sse(c)
    assert status == 200 and names(ev)[-2:] == ["error", "done"]
    err = dict(ev)["error"]
    assert err["status"] == 503 and err["retry_after"] == "30" and "boom" not in json.dumps(err)


def test_bridge_stops_spending_when_the_client_is_gone():
    cancelled = threading.Event()
    cancelled.set()
    out = {}

    def run():
        loop = asyncio.new_event_loop()
        try:
            BridgeChatModel(FakeAsyncClient(), loop, cancelled=cancelled).chat([])
        except ModelCallError as e:
            out["kind"] = e.kind

    t = threading.Thread(target=run)
    t.start(); t.join()
    assert out["kind"] == "cancelled"


ADVISORY = "data/corpus/cve/CVE-2022-0847.md"
CVE_QUERY = {"question": "What is CVE-2022-0847?"}


@contextmanager
def live_http(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            with httpx.Client(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=6) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


def provider_chunk(text=None, finish=None):
    chunk = {"id": "reply", "created": 1, "model": "gemini:test", "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}],
             "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 130}}
    return f"data: {json.dumps(chunk)}\n\n".encode()


@pytest.mark.parametrize("outcome", ["success", "provider_failure", "disconnect", "failure_before_text"])
def test_cited_stream_over_http_publishes_checked_text_while_provider_is_waiting(tmp_path, outcome):
    release = threading.Event()
    waiting = threading.Event()

    class ProviderStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if outcome == "failure_before_text":
                raise httpx.ReadError("private provider diagnostic")
            yield provider_chunk("Kernel vulnerability; contact tester@")
            yield provider_chunk(f"example.com [{ADVISORY}#1]\n\n")
            waiting.set()
            assert await asyncio.to_thread(release.wait, 5)
            if outcome == "provider_failure":
                raise httpx.ReadError("private provider diagnostic")
            yield provider_chunk(f"Local impact [{ADVISORY}#1].", finish="stop")
            yield b"data: [DONE]\n\n"

    def provider(request):
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"]["include_usage"] and "tools" not in body
        return httpx.Response(200, stream=ProviderStream(), headers={"content-type": "text/event-stream"})

    model = AsyncOpenAICompatClient("gemini:test", "http://testprovider/v1", "fake-key", name="gemini:test",
                                    price_in_per_1k=0.0015, price_out_per_1k=0.009,
                                    http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)))

    async def search(messages, tools, timeout):
        return reply(calls=[("search_corpus", {"query": "CVE-2022-0847"})])

    model.chat = search
    retriever = FakeRetriever([{"chunk_id": f"{ADVISORY}#1", "source": ADVISORY, "doc_type": "cve",
                               "section": "Description", "text": "Kernel vulnerability with local impact."}])
    settings = make_settings(model_profile="gemini", log_dir=str(tmp_path), fallback_chain=())
    backup = FakeBackupClient()
    redis_server = fakeredis.FakeServer()
    redis = fakeredis.FakeRedis(server=redis_server)
    app = make_app(settings, model_client=model, retriever=retriever,
                   redis_factory=lambda url: fakeredis.FakeAsyncRedis(server=redis_server),
                   fallback_tiers=[Tier("fake-backup", backup, settings.agent_limits())])
    events = []
    with live_http(app) as client:
        try:
            with client.stream("POST", "/ask/stream", json=CVE_QUERY, headers=H) as response:
                assert response.status_code == 200
                for line in response.iter_lines():
                    if line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        events.append((name, data))
                        if name == "answer_delta" and not release.is_set():
                            assert waiting.wait(2) and "[EMAIL]" in data["text"]
                            assert "@example.com" not in data["text"]
                            if outcome == "disconnect":
                                break
                            release.set()
        finally:
            release.set()
        deadline = time.monotonic() + 5
        path = tmp_path / "traces.jsonl"
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        trace = json.loads(path.read_text().splitlines()[0])
        budget, = redis.keys("budget:*")
        assert int(redis.get(budget)) == trace["tokens_in"] + trace["tokens_out"]
        if outcome != "failure_before_text":
            assert (trace["tokens_in"], trace["tokens_out"]) == (200, 50)
            assert backup.calls == 0
        if outcome in {"success", "disconnect"}:
            assert trace["usd"] == pytest.approx(0.00075)
        else:
            assert trace["usd"] is None     # an interrupted stream can omit final usage
        if outcome == "success":
            deltas = [d["text"] for name, d in events if name == "answer_delta"]
            assert len(deltas) == 2 and "".join(deltas) == dict(events)["answer"]["answer"]
            assert names(events)[-2:] == ["answer", "done"]
            assert dict(sse(client, CVE_QUERY)[1])["answer"]["cache"] == "hit"
        elif outcome == "provider_failure":
            assert names(events)[-2:] == ["error", "done"] and "answer" not in names(events)
            assert "private provider diagnostic" not in str(events)
            assert trace["stop"] == "model_error" and trace["fallback"] is None
            assert not redis.keys("ans:*")
        elif outcome == "failure_before_text":
            assert names(events)[-2:] == ["answer", "done"] and "answer_delta" not in names(events)
            assert dict(events)["answer"]["fallback"]["answered_by"] == backup.name
            assert backup.calls == 1 and not redis.keys("ans:*")
        else:
            assert "answer" not in names(events)
            assert not redis.keys("ans:*")
