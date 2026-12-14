"""HW4 step 1: SSE `/ask/stream` (stage events) and the bridge's cancel switch."""

from __future__ import annotations

import asyncio
import json
import threading

from src.agent.llm import ModelCallError
from src.service.deps import get_model
from src.service.models import BridgeChatModel, FakeAsyncClient
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply
from tests.service_helpers import KEY_SECURITY, make_client, make_settings

H = {"X-API-Key": KEY_SECURITY}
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
              "due_date": "2026-12-15", "assignee_team": "Data"}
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
