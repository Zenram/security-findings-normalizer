"""HW4 step 1: the Redis answer cache: complete key, TTL, and what must never be stored."""

from __future__ import annotations

import pytest

from src.agent.memory import MemoryStore
from src.service import cache
from src.service.deps import get_model
from src.service.models import FakeAsyncClient
from tests.agent_fakes import ScriptedModel, reply
from tests.service_helpers import KEY_DATA, KEY_SECURITY, make_client, make_settings

H = {"Authorization": f"Bearer {KEY_SECURITY}"}
Q = {"question": "What is the principle of least privilege?"}
BASE = dict(question="What is X?", model="m", system_version="v3", tools_version="v5", team="security",
            memory_hash="0", data_fingerprint="d", today="2026-12-08")


def _keys(c):
    return c.portal.call(c.app.state.redis.keys, "ans:*")


# ------------------------------------------------------------------ the key

@pytest.mark.parametrize("part,other", [("model", "m2"), ("system_version", "v2"), ("tools_version", "v4"),
                                        ("team", "data"), ("memory_hash", "1"), ("data_fingerprint", "e"),
                                        ("today", "2026-12-09"), ("question", "What is Y?")])
def test_every_part_of_the_key_changes_the_key(part, other):
    assert cache.cache_key(**BASE) != cache.cache_key(**{**BASE, part: other})


def test_key_parts_are_exactly_the_documented_ones():
    assert set(BASE) == set(cache.KEY_PARTS)
    with pytest.raises(ValueError):
        cache.cache_key(**{k: v for k, v in BASE.items() if k != "team"})
    with pytest.raises(ValueError):
        cache.cache_key(**BASE, extra="x")


@pytest.mark.parametrize("a,b,same", [
    ("What is X?", "  what   is x ", True), ("What is X?", "WHAT IS X", True), ("What is X?!", "what is x.", True),
    ("What is C++?", "What is C?", False), ("CVE-2021-44228", "CVE 2021 44228", False), ("a b", "ab", False)])
def test_question_normalisation(a, b, same):
    assert (cache.normalize_question(a) == cache.normalize_question(b)) is same


# ------------------------------------------------------------------ hit / miss through the API

def test_second_identical_question_is_a_hit_and_calls_no_model():
    model = FakeAsyncClient()
    with make_client(model_client=model) as c:
        first = c.post("/ask", json=Q, headers=H).json()
        second = c.post("/ask", json={"question": "  what is the PRINCIPLE of least privilege ? "}, headers=H).json()
    assert first["cache"] == "miss" and second["cache"] == "hit"
    assert model.calls == 1
    assert second["answer"] == first["answer"]
    assert second["tokens_in"] == 0 and second["tokens_out"] == 0 and second["usd"] == 0.0
    assert second["trace_id"] != first["trace_id"]


def test_entries_expire():
    with make_client(make_settings(cache_ttl_seconds=100)) as c:
        c.post("/ask", json=Q, headers=H)
        (key,) = _keys(c)
        assert 0 < c.portal.call(c.app.state.redis.ttl, key) <= 100


def test_another_team_does_not_get_the_answer_cached_for_security():
    model = FakeAsyncClient()
    with make_client(model_client=model) as c:
        c.post("/ask", json=Q, headers=H)
        r = c.post("/ask", json=Q, headers={"Authorization": f"Bearer {KEY_DATA}"}).json()
    assert r["cache"] == "miss" and model.calls == 2


def test_other_user_memory_other_answer():
    memory = MemoryStore(None)
    model = FakeAsyncClient()
    with make_client(model_client=model, memory=memory) as c:
        c.post("/ask", json=Q, headers=H)
        memory.record_feedback("anna", "down", "answer in two sentences at most")     # anna's style rules change
        r = c.post("/ask", json=Q, headers=H).json()
    assert r["cache"] == "miss" and model.calls == 2


@pytest.mark.parametrize("change", ["system_version", "tools_version", "model_name", "today"])
def test_prompt_tools_model_or_date_change_is_a_miss(change, monkeypatch):
    """The brief's mistake: a key of the question text alone serves old answers after a prompt change."""
    model = FakeAsyncClient()
    with make_client(model_client=model) as c:
        c.post("/ask", json=Q, headers=H)
        if change == "system_version":
            c.app.state.system_version = "v2"
        elif change == "tools_version":
            c.app.state.tools_version = "v4"
        elif change == "model_name":
            model.name = "fake:another-model"
        else:
            monkeypatch.setenv("TODAY", "2031-01-01")
        r = c.post("/ask", json=Q, headers=H).json()
    assert r["cache"] == "miss" and model.calls == 2


def test_changed_data_fingerprint_is_a_miss():
    model = FakeAsyncClient()
    with make_client(model_client=model) as c:
        c.post("/ask", json=Q, headers=H)
        c.app.state.data_fingerprint = "a different corpus"
        assert c.post("/ask", json=Q, headers=H).json()["cache"] == "miss"


# ------------------------------------------------------------------ what is never stored

def test_provider_errors_are_not_cached():
    from src.agent.llm import ModelCallError

    class Flaky(FakeAsyncClient):
        async def chat(self, messages, tools, timeout):
            self.calls += 1
            if self.calls == 1:
                raise ModelCallError("unavailable", "down")
            return await super().chat(messages, tools, timeout)

    with make_client(model_client=Flaky()) as c:
        assert c.post("/ask", json=Q, headers=H).status_code == 503
        assert _keys(c) == []
        r = c.post("/ask", json=Q, headers=H)
    assert r.status_code == 200 and r.json()["cache"] == "miss"


def test_limit_stops_and_pending_actions_and_failed_tools_are_not_cached():
    ticket = {"finding_id": "aspm__ox_issues_active_sanitized__row3:0", "subject": "Patch OpenSSL on data_app_2",
              "description": "Upgrade the vulnerable OpenSSL package on data_app_2.", "priority": "high",
              "due_date": "2026-12-15", "assignee_team": "Data"}
    scripts = {
        "pending": lambda: ScriptedModel([reply(calls=[("create_ticket_draft", ticket)]), reply(content="needs approval")]),
        "tool_failed": lambda: ScriptedModel([reply(calls=[("get_finding", {"finding_id": "no-such-finding"})]),
                                              reply(content="That finding does not exist; I could not find it.")]),
        "limit": lambda: ScriptedModel([reply(calls=[("find_by_cve", {"cve_id": "CVE-2021-44228"})])] * 9),
    }
    for name, make in scripts.items():
        with make_client() as c:
            c.app.dependency_overrides[get_model] = make
            r = c.post("/ask", json={"question": f"question for {name}"}, headers=H)
            assert r.status_code == 200, (name, r.text)
            assert _keys(c) == [], (name, r.json()["stop"])


def test_cacheable_rules_on_synthetic_traces():
    ok = {"stop": "answered", "answer": "a", "pending_action": None, "tool_calls": [
        {"status": "ok", "side_effect": False}]}
    assert cache.cacheable(ok)
    assert cache.cacheable({**ok, "tool_calls": []})
    assert not cache.cacheable({**ok, "stop": "max_steps"})
    assert not cache.cacheable({**ok, "answer": None})
    assert not cache.cacheable({**ok, "pending_action": {"tool": "create_ticket_draft"}})
    for status in ("error", "blocked", "needs_confirmation", "skipped", "unknown_outcome", "service_unavailable"):
        assert not cache.cacheable({**ok, "tool_calls": [{"status": status, "side_effect": False}]}), status
    assert not cache.cacheable({**ok, "tool_calls": [{"status": "ok", "side_effect": True}]})


@pytest.mark.anyio
async def test_a_broken_cache_is_a_miss_not_an_error():
    class Broken:
        async def get(self, key):
            raise ConnectionError("down")

        async def set(self, *a, **k):
            raise ConnectionError("down")

    assert await cache.get(Broken(), "ans:x") is None
    await cache.put(Broken(), "ans:x", None, 10)        # must not raise (the payload is never built on failure paths)


@pytest.fixture
def anyio_backend():
    return "asyncio"
