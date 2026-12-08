"""HW4 step 1: the async model client, the thread bridge (hm4_plan D2) and provider errors mapped to 503."""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from src.agent.llm import ModelCallError
from src.service import models
from src.service.models import AsyncOpenAICompatClient, BridgeChatModel, FakeAsyncClient
from tests.service_helpers import KEY_SECURITY, make_app, make_client

H = {"X-API-Key": KEY_SECURITY}


# ------------------------------------------------------------------ the bridge

def test_bridge_refuses_to_run_on_the_event_loop_thread():
    """A sync call on the loop thread would block every other request: it must fail loudly, not hang."""
    bridge = BridgeChatModel(FakeAsyncClient(), asyncio.new_event_loop())
    with pytest.raises(RuntimeError, match="worker thread"):
        bridge.chat([{"role": "user", "content": "x"}])


def test_model_calls_run_on_the_event_loop_not_in_the_worker_thread(monkeypatch):
    import src.service.app as app_mod

    agent_threads = set()
    real = app_mod.run_agent_sync

    def spy(*args, **kwargs):
        agent_threads.add(threading.current_thread().name)
        return real(*args, **kwargs)

    monkeypatch.setattr(app_mod, "run_agent_sync", spy)
    client = FakeAsyncClient()
    with make_client(model_client=client) as c:
        assert c.post("/ask", json={"question": "hello"}, headers=H).status_code == 200
    assert client.calls == 1
    assert agent_threads and client.threads
    assert not (agent_threads & client.threads)          # the agent loop and the model coroutine are on different threads


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_concurrent_requests_overlap_instead_of_queueing():
    """The graded 'sync SDK inside async def' mistake: tests are green but the server serves one request at a time.
    8 requests that each wait 0.4 s for the 'provider' must finish in about 0.4 s, not 8 x 0.4 s, and the event loop
    must keep answering while they wait."""
    client = FakeAsyncClient(delay=0.4)
    app = make_app(model_client=client)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            gaps, stop = [], False

            async def heartbeat():
                last = time.perf_counter()
                while not stop:
                    await asyncio.sleep(0.02)
                    now = time.perf_counter()
                    gaps.append(now - last)
                    last = now

            hb = asyncio.create_task(heartbeat())
            t0 = time.perf_counter()
            rs = await asyncio.gather(*[http.post("/ask", json={"question": f"question number {i}"}, headers=H)
                                        for i in range(8)])
            wall = time.perf_counter() - t0
            stop = True
            await hb
    assert [r.status_code for r in rs] == [200] * 8
    assert client.calls == 8
    assert wall < 1.6, f"8 x 0.4 s took {wall:.2f} s: requests are being served one after another"
    assert max(gaps) < 0.25, f"the event loop was blocked for {max(gaps):.2f} s"


# ------------------------------------------------------------------ provider errors -> 503, never 500

class _Failing(FakeAsyncClient):
    def __init__(self, kind: str):
        super().__init__()
        self.kind = kind

    async def chat(self, messages, tools, timeout):
        raise ModelCallError(self.kind, "scripted provider failure with details")


@pytest.mark.parametrize("kind", ["timeout", "rate_limit", "unavailable", "auth", "bad_request", "other"])
def test_provider_failure_is_503_with_retry_after_and_no_internals(kind):
    with make_client(model_client=_Failing(kind)) as c:
        r = c.post("/ask", json={"question": "hello"}, headers=H)
    assert r.status_code == 503
    assert r.headers["retry-after"] == "30"
    assert "scripted provider failure" not in r.text          # provider text is not echoed to the caller


def test_a_hung_provider_is_cut_off_by_the_bridge(monkeypatch):
    class Hung(FakeAsyncClient):
        async def chat(self, messages, tools, timeout):
            await asyncio.sleep(30)

    monkeypatch.setattr(models, "BRIDGE_GRACE_SECONDS", 0.0)
    monkeypatch.setenv("AGENT_MAX_SECONDS", "1")             # the agent passes max(limit - elapsed, 1) as the timeout
    with make_client(model_client=Hung()) as c:
        t0 = time.perf_counter()
        r = c.post("/ask", json={"question": "hello"}, headers=H)
    assert r.status_code == 503
    assert time.perf_counter() - t0 < 5


# ------------------------------------------------------------------ the real async client, no network

def _client(handler, **kw) -> AsyncOpenAICompatClient:
    return AsyncOpenAICompatClient("m", "http://provider.test/v1", "k", name="test:m", price_in_per_1k=0.001,
                                   price_out_per_1k=0.002, max_retries=0,
                                   http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kw)


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 1, "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "search_corpus", "arguments": "{}"},
                            "extra_content": {"google": {"thought_signature": "sig"}}}]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 1120}})


@pytest.mark.anyio
async def test_async_client_parses_tool_calls_signature_and_hidden_reasoning_tokens():
    reply = await _client(_ok).chat([{"role": "user", "content": "x"}], [{"type": "function"}], 5.0)
    assert reply.tool_calls[0].name == "search_corpus" and reply.tool_calls[0].extra == {"google": {"thought_signature": "sig"}}
    assert (reply.tokens_in, reply.tokens_out, reply.tokens_reasoning) == (100, 1020, 1000)   # total - prompt
    assert reply.finish_reason == "tool_calls"


@pytest.mark.anyio
@pytest.mark.parametrize("status,kind", [(429, "rate_limit"), (503, "unavailable"), (500, "unavailable"),
                                         (401, "auth"), (400, "bad_request")])
async def test_async_client_maps_http_errors_to_the_same_kinds_as_the_sync_client(status, kind):
    client = _client(lambda request: httpx.Response(status, json={"error": {"message": "boom"}}))
    with pytest.raises(ModelCallError) as e:
        await client.chat([{"role": "user", "content": "x"}], None, 5.0)
    assert e.value.kind == kind


@pytest.mark.anyio
async def test_async_client_maps_timeout_and_connection_errors():
    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    def down(request):
        raise httpx.ConnectError("down", request=request)

    with pytest.raises(ModelCallError) as e:
        await _client(slow).chat([], None, 1.0)
    assert e.value.kind == "timeout"
    with pytest.raises(ModelCallError) as e:
        await _client(down).chat([], None, 1.0)
    assert e.value.kind == "unavailable"
