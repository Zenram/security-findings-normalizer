"""HW4 step 1: skeleton. Health, auth (key -> team), schemas (422 not 500), settings, the guard through the API."""

from __future__ import annotations

import pytest

from tests.agent_fakes import ScriptedModel, reply
from tests.service_helpers import KEY_DATA, KEY_SECURITY, RAW_KEYS, fake_redis_factory, make_client, make_settings
from src.service.deps import get_model
from src.service.schemas import MAX_QUESTION_CHARS
from src.service.settings import Settings, SettingsError, parse_api_keys

H = lambda key: {"X-API-Key": key}  # noqa: E731


# ------------------------------------------------------------------ health

def test_health_ok_with_redis():
    with make_client() as c:
        r = c.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "redis": "ok", "model_profile": "fake"}


def test_health_is_503_degraded_when_redis_is_down():
    class DeadRedis:
        async def ping(self):
            raise ConnectionError("down")

        async def aclose(self):
            return None

    with make_client(redis_factory=lambda url: DeadRedis()) as c:
        r = c.get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "degraded" and r.json()["redis"] == "down"


def test_health_needs_no_key():
    with make_client() as c:
        assert c.get("/health").status_code == 200


# ------------------------------------------------------------------ auth

def test_ask_without_key_is_401_not_500():
    with make_client() as c:
        r = c.post("/ask", json={"question": "hello"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "ApiKey"


def test_ask_with_unknown_key_is_401():
    with make_client() as c:
        assert c.post("/ask", json={"question": "hello"}, headers=H("not-a-real-key-000000000")).status_code == 401
        assert c.post("/ask", json={"question": "hello"}, headers=H("")).status_code == 401


def test_ask_with_valid_key_runs_the_agent_with_the_fake_model():
    with make_client() as c:
        r = c.post("/ask", json={"question": "hello"}, headers=H(KEY_SECURITY))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stop"] == "answered" and body["answer"].startswith("[fake model]")
    assert body["model"] == "fake:service-smoke"
    assert body["steps"] == 1 and body["tools_used"] == []
    assert len(body["trace_id"]) == 32


def test_trace_ids_differ_between_requests():
    with make_client() as c:
        ids = {c.post("/ask", json={"question": "hello"}, headers=H(KEY_SECURITY)).json()["trace_id"] for _ in range(3)}
    assert len(ids) == 3


def test_a_body_that_names_a_team_or_user_is_rejected():
    with make_client() as c:
        for payload in ({"question": "hi", "team": "security"}, {"question": "hi", "user": "root"},
                        {"question": "hi", "caller": "security"}):
            assert c.post("/ask", json=payload, headers=H(KEY_DATA)).status_code == 422


DEVOPS_FINDING = "linpeas__linpeas_alpine_3.20_sanitized:2"          # owned by DevOps: `data` must not read it


def test_access_scope_comes_from_the_key():
    """The same tool call is allowed for the security key and denied for the data key."""
    def scripted():
        return ScriptedModel([reply(calls=[("get_finding", {"finding_id": DEVOPS_FINDING})]), reply(content=f"Looked up {DEVOPS_FINDING}.")])

    def status_for(key: str) -> str:
        with make_client() as c:
            c.app.dependency_overrides[get_model] = scripted
            body = c.post("/ask", json={"question": "show that finding"}, headers=H(key)).json()
        return body["tools_used"][0]["status"]

    assert status_for(KEY_SECURITY) == "ok"
    assert status_for(KEY_DATA) != "ok"


# ------------------------------------------------------------------ schemas: 422, never 500

@pytest.mark.parametrize("payload", [
    {}, {"question": ""}, {"question": "   \n\t "}, {"question": 123}, {"question": None}, {"question": ["a"]},
    {"question": "x" * (MAX_QUESTION_CHARS + 1)}, {"question": "ok", "extra": 1},
])
def test_bad_body_is_422(payload):
    with make_client() as c:
        r = c.post("/ask", json=payload, headers=H(KEY_SECURITY))
    assert r.status_code == 422, r.text


def test_malformed_json_is_422():
    with make_client() as c:
        r = c.post("/ask", content=b"{not json", headers={**H(KEY_SECURITY), "content-type": "application/json"})
    assert r.status_code == 422


def test_question_at_the_limit_is_accepted():
    with make_client() as c:
        r = c.post("/ask", json={"question": "x" * MAX_QUESTION_CHARS}, headers=H(KEY_SECURITY))
    assert r.status_code == 200


# ------------------------------------------------------------------ D5: no side effect through the API

def test_ticket_request_comes_back_as_a_pending_action_and_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_OUTBOX", str(tmp_path))
    args = {"finding_id": "aspm__ox_issues_active_sanitized__row3:0", "subject": "Patch OpenSSL on data_app_2",
            "description": "Upgrade the vulnerable OpenSSL package on data_app_2.", "priority": "high",
            "due_date": "2026-12-15", "assignee_team": "Data"}

    def scripted():
        return ScriptedModel([reply(calls=[("create_ticket_draft", args)]), reply(content="needs approval")])

    with make_client() as c:
        c.app.dependency_overrides[get_model] = scripted
        r = c.post("/ask", json={"question": "open a ticket for that finding"}, headers=H(KEY_SECURITY))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stop"] == "awaiting_confirmation"
    assert body["pending_action"]["tool"] == "create_ticket_draft"
    assert list(tmp_path.rglob("*.json")) == []             # nothing was executed


# ------------------------------------------------------------------ settings

def test_parse_api_keys_ok_and_digest_only():
    table = parse_api_keys(RAW_KEYS)
    assert {p.team for p in table.values()} == {"security", "data"}
    assert all(len(p.key_id) == 8 for p in table.values())
    assert KEY_SECURITY not in repr(make_settings())         # the table is not printed


@pytest.mark.parametrize("raw", [
    "", "   ", "short:security:anna", "a-long-enough-key-00000:nobody:anna", "a-long-enough-key-00000:security",
    "a-long-enough-key-00000:security:bad user!", "a-long-enough-key-00000:security:../x",
    "a-long-enough-key-00000:security:a,a-long-enough-key-00000:data:b",
])
def test_parse_api_keys_rejects_bad_values(raw):
    with pytest.raises(SettingsError):
        parse_api_keys(raw)


def test_unknown_profile_is_rejected():
    with pytest.raises(SettingsError):
        make_settings(model_profile="nope")


def test_gemini_profile_without_a_key_refuses_to_start(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("src.config.GEMINI_API_KEY", "", raising=False)
    with pytest.raises(SettingsError, match="GEMINI_API_KEY"):
        with make_client(make_settings(model_profile="gemini")):
            pass


def test_gemini_and_ollama_profiles_start_and_report_their_profile(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key-for-startup-only")
    for profile in ("gemini", "ollama"):
        with make_client(make_settings(model_profile=profile), retriever=object()) as c:   # no model call is made
            assert c.get("/health").json()["model_profile"] == profile


def test_missing_retrieval_index_refuses_to_start_with_a_clear_message(monkeypatch):
    def boom():
        raise FileNotFoundError("data/rag/chunks.jsonl")
    monkeypatch.setattr("src.agent.tools.default_retriever_factory", boom)
    with pytest.raises(SettingsError, match="ingest"):
        with make_client(make_settings(retriever=True)):
            pass


def test_ollama_profile_gets_a_longer_wall_clock(monkeypatch):
    monkeypatch.delenv("AGENT_MAX_SECONDS", raising=False)
    assert make_settings(model_profile="ollama").agent_limits().max_seconds == 300.0
    assert make_settings(model_profile="gemini").agent_limits().max_seconds == 60.0
    monkeypatch.setenv("AGENT_MAX_SECONDS", "42")
    assert make_settings(model_profile="ollama").agent_limits().max_seconds == 42.0


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEYS", RAW_KEYS)
    monkeypatch.setenv("MODEL_PROFILE", "fake")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/1")
    s = Settings.from_env()
    assert s.model_profile == "fake" and s.redis_url == "redis://redis:6379/1" and len(s.api_keys) == 2


def test_app_without_keys_refuses_to_start(monkeypatch):
    monkeypatch.delenv("SERVICE_API_KEYS", raising=False)
    from fastapi.testclient import TestClient
    from src.service.app import create_app
    with pytest.raises(SettingsError):
        with TestClient(create_app(redis_factory=fake_redis_factory)):
            pass


def test_production_redis_client_decodes_responses():
    """Found by the first run against a real Redis: without this flag HGETALL returns bytes, every job lookup missed and
    every job was a 404, while all fakeredis tests (built with decode_responses=True) were green."""
    from src.service.app import default_redis_factory
    client = default_redis_factory("redis://localhost:6379/0")
    assert client.connection_pool.connection_kwargs["decode_responses"] is True
