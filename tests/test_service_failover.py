"""HW4 step 5: model failover (primary -> backup tiers -> 503). No key, no network, no Redis (fakeredis, scripted clients)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from src.agent.config import Limits
from src.agent.llm import ModelCallError, Reply, ToolCall
from src.service import failover
from src.service import models as models_mod
from src.service.models import FakeAsyncClient, FakeBackupClient, Tier, build_fallbacks
from src.service.settings import SettingsError
from tests.service_helpers import KEY_SECURITY, make_client, make_settings

H = {"X-API-Key": KEY_SECURITY}
Q = {"question": "What do the standards say about least privilege?"}
LIMITS = Limits.from_env()


class Down(FakeAsyncClient):
    """A primary whose provider is down (every call raises `kind`)."""

    name = "fake:primary"

    def __init__(self, kind="unavailable", **kw):
        super().__init__(**kw)
        self.kind = kind

    async def chat(self, messages, tools, timeout):
        self.calls += 1
        raise ModelCallError(self.kind, "provider detail that must not reach the caller")


class FailsOnce(FakeAsyncClient):
    """The provider is down for the first request only (the first call), then it recovers."""

    name = "fake:primary"

    async def chat(self, messages, tools, timeout):
        if self.calls == 0:
            self.calls += 1
            raise ModelCallError("unavailable", "blip")
        return await super().chat(messages, tools, timeout)


class Switchable(FakeAsyncClient):
    """Answers until `down` is set, then behaves like a provider outage."""

    name = "fake:primary"
    down = False

    async def chat(self, messages, tools, timeout):
        if self.down:
            self.calls += 1
            raise ModelCallError("unavailable", "outage")
        return await super().chat(messages, tools, timeout)


class ToolThenDown(FakeAsyncClient):
    """Step 1 asks for a tool (and spends tokens), step 2 the provider fails: the failure is in the MIDDLE of a request."""

    name = "fake:primary"
    price_in_per_1k = price_out_per_1k = 1.0

    async def chat(self, messages, tools, timeout):
        self.calls += 1
        if self.calls == 1:
            return Reply(content=None, tool_calls=[ToolCall("c1", "find_by_cve", json.dumps({"cve_id": "CVE-2021-44228"}))],
                         tokens_in=10, tokens_out=10, finish_reason="tool_calls")
        raise ModelCallError("timeout", "slow")


class Recording(FakeBackupClient):
    """A backup that remembers the messages of each call and has its own price."""

    price_in_per_1k = price_out_per_1k = 0.5

    def __init__(self, **kw):
        super().__init__(**kw)
        self.seen: list[list[str]] = []

    async def chat(self, messages, tools, timeout):
        self.seen.append([m["role"] for m in messages])
        return await super().chat(messages, tools, timeout)


def tier(client, name="fake-backup", limits=LIMITS):
    return Tier(name=name, client=client, limits=limits)


def client_with(primary, *backups, **settings):
    return make_client(make_settings(**settings), model_client=primary, fallback_tiers=[tier(b) for b in backups])


def ask(c, payload=Q, path="/ask"):
    return c.post(path, json=payload, headers=H)


# ------------------------------------------------------------------ the switch

def test_when_the_primary_provider_is_down_the_backup_answers_and_says_so():
    primary, backup = Down("unavailable"), FakeBackupClient()
    with client_with(primary, backup) as c:
        r = ask(c)
    body = r.json()
    assert r.status_code == 200 and body["stop"] == "answered" and body["answer"].startswith("[fake backup model]")
    assert body["model"] == "fake:backup" and (primary.calls, backup.calls) == (1, 1)
    fb = body["fallback"]
    assert fb["answered_by"] == "fake:backup" and fb["failed"] == [{"model": "fake:primary", "reason": "unavailable"}]
    assert "fake:primary (unavailable)" in fb["notice"] and "fake:backup" in fb["notice"] and "not cached" in fb["notice"]
    assert "provider detail" not in json.dumps(body)                       # the provider's own text never reaches the caller


@pytest.mark.parametrize("kind", ["timeout", "unavailable", "rate_limit"])
def test_timeouts_5xx_and_provider_429_trigger_the_switch(kind):
    backup = FakeBackupClient()
    with client_with(Down(kind), backup) as c:
        body = ask(c).json()
    assert body["fallback"]["failed"][0]["reason"] == kind and backup.calls == 1


@pytest.mark.parametrize("kind", ["auth", "bad_request", "other", "cancelled"])
def test_other_errors_do_not_switch_models(kind):
    backup = FakeBackupClient()
    with client_with(Down(kind), backup) as c:
        r = ask(c)
    assert r.status_code == 503 and backup.calls == 0


def test_a_failure_in_the_middle_of_a_request_restarts_it_from_scratch_on_the_backup():
    primary, backup = ToolThenDown(), Recording()
    with client_with(primary, backup) as c:
        body = ask(c).json()
    assert primary.calls == 2 and backup.seen == [["system", "user"]]      # no assistant or tool turn of the failed attempt
    assert body["model"] == "fake:backup" and body["fallback"]["failed"][0]["reason"] == "timeout"


def test_tokens_and_cost_of_every_attempt_are_charged_at_each_models_own_price():
    primary, backup = ToolThenDown(), Recording()
    with client_with(primary, backup) as c:
        body = ask(c).json()
        used = c.get("/metrics", headers=H).json()["saturation"]["budget"]["used_tokens"]
    assert (body["tokens_in"], body["tokens_out"]) == (20, 20)                # 10+10 spent on the failed attempt, 10+10 on the backup
    assert body["usd"] == pytest.approx(0.02 + 0.01)                          # primary price 1.0 per 1K, backup price 0.5 per 1K
    assert used == 40                                                         # the daily budget sees both attempts
    assert body["seconds"] >= 0 and "failover" in body["stages_ms"]


def test_when_every_tier_fails_the_caller_gets_503_not_500(tmp_path):
    with client_with(Down("unavailable"), Down("timeout"), log_dir=str(tmp_path)) as c:
        r = ask(c)
        m = c.get("/metrics", headers=H).json()
    assert r.status_code == 503 and r.headers["Retry-After"] == "30" and "provider detail" not in r.text
    assert m["errors"]["fallback"] == {"primary_failures": 1, "answered_by": {}, "exhausted": 1}
    assert m["errors"]["provider"] == {"unavailable": 1, "timeout": 1} and m["errors"]["http_5xx"] == 1
    rec = [json.loads(x) for x in (tmp_path / "traces.jsonl").read_text(encoding="utf-8").splitlines()][0]
    assert rec["http_status"] == 503 and rec["fallback"]["answered_by"] is None and len(rec["fallback"]["failed"]) == 2


def test_no_backup_configured_keeps_the_old_behaviour():
    with make_client(model_client=Down("unavailable")) as c:
        r = ask(c)
        assert r.status_code == 503 and "fallback" not in r.text
        assert c.get("/metrics", headers=H).json()["errors"]["fallback"]["primary_failures"] == 1


# ------------------------------------------------------------------ cache

def test_a_backup_answer_is_never_cached_and_the_primary_is_used_again_when_it_recovers():
    primary, backup = FailsOnce(), FakeBackupClient()
    with client_with(primary, backup) as c:
        first, second, third = ask(c).json(), ask(c).json(), ask(c).json()
    assert first["fallback"] and first["cache"] == "miss"
    assert second["fallback"] is None and second["model"] == "fake:primary" and second["cache"] == "miss"   # nothing was stored
    assert third["cache"] == "hit" and third["model"] == "fake:primary"                                   # the primary answer was
    assert backup.calls == 1


def test_a_cached_answer_is_served_even_while_the_primary_is_down():
    primary = Switchable()
    with client_with(primary, FakeBackupClient()) as c:
        assert ask(c).json()["cache"] == "miss"                                # the primary answers and the answer is cached
        primary.down, before = True, primary.calls
        again = ask(c).json()
    assert again["cache"] == "hit" and again["fallback"] is None and again["model"] == "fake:primary" and primary.calls == before


def test_a_client_that_leaves_during_the_switch_stops_the_backup_call():
    import asyncio
    import threading

    from src.service.deps import get_model
    from src.service.models import BridgeChatModel

    gone = threading.Event()

    class LeavesThenFails(Down):
        async def chat(self, messages, tools, timeout):
            gone.set()                                                         # the client disconnects while the primary fails
            return await super().chat(messages, tools, timeout)

    backup = FakeBackupClient()
    primary = LeavesThenFails("unavailable")

    async def model():
        return BridgeChatModel(primary, asyncio.get_running_loop(), cancelled=gone)

    with client_with(primary, backup) as c:
        c.app.dependency_overrides[get_model] = model
        r = ask(c)
    assert r.status_code == 503 and backup.calls == 0                          # no money is spent for a client that is gone


# ------------------------------------------------------------------ notification, stream, jobs, alert, logs

def test_the_stream_announces_the_switch():
    with client_with(Down("rate_limit"), FakeBackupClient()) as c:
        with c.stream("POST", "/ask/stream", json=Q, headers=H) as r:
            data = [json.loads(x[6:]) for x in r.iter_lines() if x.startswith("data: ")]
    assert {"stage": "fallback", "from": "fake:primary", "to": "fake:backup", "reason": "rate_limit"} in data
    answer = [d for d in data if d.get("answer")][0]
    assert answer["fallback"]["answered_by"] == "fake:backup"


def test_a_job_result_carries_the_fallback_notice():
    with client_with(Down("unavailable"), FakeBackupClient()) as c:
        job = c.post("/jobs", json=Q, headers=H).json()
        done = c.get(job["status_url"], headers=H).json()
    assert done["status"] == "done" and done["result"]["fallback"]["answered_by"] == "fake:backup"


def test_the_switch_is_in_the_error_log_the_trace_and_the_metrics(tmp_path):
    with client_with(Down("unavailable"), FakeBackupClient(), log_dir=str(tmp_path)) as c:
        body = ask(c).json()
        m = c.get("/metrics", headers=H).json()
    log_text = (tmp_path / "errors.log").read_text(encoding="utf-8")
    assert re.search(r"WARNING service: model fallback: trace=%s .*failed=\[fake:primary \(unavailable\)\] answered_by=fake:backup" % body["trace_id"], log_text)
    rec = json.loads((tmp_path / "traces.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rec["model"] == "fake:backup" and rec["fallback"]["answered_by"] == "fake:backup"
    assert "failover" in [s["name"] for s in rec["stages"]]
    assert m["errors"]["fallback"] == {"primary_failures": 1, "answered_by": {"fake:backup": 1}, "exhausted": 0}
    assert m["errors"]["provider"] == {"unavailable": 1}


def test_the_provider_alert_counts_primary_failures_even_when_the_backup_saves_every_request(tmp_path):
    with client_with(Down("unavailable"), FakeBackupClient(), log_dir=str(tmp_path), alert_min_requests=3) as c:
        for i in range(3):
            assert ask(c, {"question": f"question number {i}"}).status_code == 200      # every user got an answer
        alerts = c.get("/metrics", headers=H).json()["alerts"]
    assert alerts[0]["name"] == "provider_errors_high" and alerts[0]["firing"]
    assert (tmp_path / "errors.log").read_text(encoding="utf-8").count("ALERT provider_errors_high FIRING") == 1


# ------------------------------------------------------------------ run_with_failover, alone

def _trace(model, stop="answered", detail="", seconds=1.0, tin=5, tout=5, usd=0.0, flags=()):
    return {"model": model, "stop": stop, "stop_detail": detail, "seconds": seconds, "tokens_in": tin, "tokens_out": tout,
            "usd": usd, "usd_known": usd is not None, "guard_flags": list(flags), "steps": [], "tool_calls": []}


def _model(name):
    return SimpleNamespace(name=name)


def test_every_attempt_gets_its_own_limits_and_the_primary_none():
    seen = []
    script = {"a": _trace("a", "model_error", "unavailable: x"), "b": _trace("b", "model_error", "timeout: y"), "c": _trace("c")}

    def runner(state, principal, model, question, emit=None, *, limits=None):
        seen.append((model.name, limits))
        return script[model.name]

    out = failover.run_with_failover(None, None, _model("a"), [(_model("b"), "L_B"), (_model("c"), "L_C")], "q", runner=runner)
    assert seen == [("a", None), ("b", "L_B"), ("c", "L_C")] and out["model"] == "c"
    assert out["fallback"] == {"failed": [{"model": "a", "reason": "unavailable"}, {"model": "b", "reason": "timeout"}],
                               "answered_by": "c"}
    assert out["tokens_in"] == 15 and out["seconds"] == 3.0 and out["failover_ms"] == 2000.0


def test_without_a_failure_the_trace_is_the_runners_own_and_untouched():
    t = _trace("a")
    out = failover.run_with_failover(None, None, _model("a"), [(_model("b"), "L")], "q", runner=lambda *a, **k: t)
    assert out is t and "fallback" not in t and "failover_ms" not in t


def test_document_flags_of_a_failed_attempt_are_not_lost_and_unknown_prices_stay_unknown():
    flag = {"where": "document", "tool": "search_corpus", "rules": ["x"]}
    script = {"a": _trace("a", "model_error", "unavailable: x", flags=[flag], usd=None), "b": _trace("b", usd=0.1)}
    out = failover.run_with_failover(None, None, _model("a"), [(_model("b"), "L")], "q", runner=lambda s, p, m, q, e=None, **k: script[m.name])
    assert out["guard_flags"] == [flag] and out["usd"] is None and out["usd_known"] is False


def test_only_provider_outages_count_as_failover_kinds():
    assert failover.failure_kind(_trace("a", "model_error", "rate_limit: 429")) == "rate_limit"
    assert failover.failure_kind(_trace("a", "model_error", "the model returned an empty reply 2 time(s)")) is None
    assert failover.failure_kind(_trace("a", "model_error", "auth: bad key")) is None
    assert failover.failure_kind(_trace("a", "answered")) is None


# ------------------------------------------------------------------ settings and tier construction

def test_default_chains_per_profile_and_the_env_override(monkeypatch):
    assert make_settings(model_profile="gemini").chain == ("gemini-lite", "ollama")
    assert make_settings(model_profile="ollama").chain == () and make_settings().chain == ()
    assert make_settings(model_profile="gemini", fallback_chain=("ollama",)).chain == ("ollama",)
    assert make_settings(model_profile="gemini", fallback_chain=()).chain == ()
    monkeypatch.setenv("MODEL_PROFILE", "gemini")
    for raw, want in (("gemini-lite, ollama", ("gemini-lite", "ollama")), ("none", ()), ("", None)):
        monkeypatch.setenv("FALLBACK_CHAIN", raw)
        monkeypatch.setenv("SERVICE_API_KEYS", "a-long-enough-test-key-1:security:me")
        assert models_mod.Settings.from_env().fallback_chain == want


def test_a_wrong_chain_is_refused_at_startup():
    with pytest.raises(SettingsError):
        make_settings(model_profile="gemini", fallback_chain=("fake-backup",))
    with pytest.raises(SettingsError):
        make_settings(model_profile="ollama", fallback_chain=("ollama",))
    with pytest.raises(SettingsError):
        make_settings(model_profile="gemini", fallback_chain=("ollama", "ollama"))
    with pytest.raises(SettingsError):
        make_settings(fallback_chain=("gemini-lite",))
    with pytest.raises(SettingsError):
        make_settings(model_profile="gemini", fake_backup_failure="timeout")
    with pytest.raises(SettingsError):
        make_settings(fake_backup_failure="exploded")


def test_each_tier_has_its_own_wall_clock(monkeypatch):
    monkeypatch.delenv("AGENT_MAX_SECONDS", raising=False)
    s = make_settings(model_profile="gemini")
    assert s.limits_for("gemini-lite").max_seconds == 60.0 and s.limits_for("ollama").max_seconds == 300.0
    assert s.agent_limits().max_seconds == 60.0
    monkeypatch.setenv("AGENT_MAX_SECONDS", "42")
    assert s.limits_for("ollama").max_seconds == 42.0                        # an explicit setting wins


def test_build_fallbacks_for_the_gemini_profile(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.delenv("AGENT_MAX_SECONDS", raising=False)
    monkeypatch.setenv("GEMINI_LITE_INPUT_PRICE_PER_1K", "0.0003")
    monkeypatch.setenv("GEMINI_LITE_OUTPUT_PRICE_PER_1K", "0.0025")
    monkeypatch.delenv("GEMINI_LITE_MODEL", raising=False)
    lite, ollama = build_fallbacks(make_settings(model_profile="gemini"))
    assert lite.client.name == "gemini:gemini-3.5-flash-lite" and lite.limits.max_seconds == 60.0
    assert (lite.client.price_in_per_1k, lite.client.price_out_per_1k) == (0.0003, 0.0025)
    assert ollama.client.name.startswith("ollama:") and ollama.limits.max_seconds == 300.0
    assert ollama.client.price_in_per_1k == 0.0 and ollama.client.default_timeout == 300.0


def test_the_lite_tier_needs_a_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(models_mod.cfg, "GEMINI_API_KEY", "")
    with pytest.raises(SettingsError):
        build_fallbacks(make_settings(model_profile="gemini", fallback_chain=("gemini-lite",)))


def test_the_fake_profile_chain_is_built_from_settings_and_works_end_to_end():
    s = make_settings(fallback_chain=("fake-backup",), fake_model_failure="unavailable")
    with make_client(s) as c:
        body = ask(c).json()
        assert body["model"] == "fake:backup" and body["fallback"]["failed"][0]["model"] == "fake:service-smoke"
    s = make_settings(fallback_chain=("fake-backup",), fake_model_failure="unavailable", fake_backup_failure="timeout")
    with make_client(s) as c:
        assert ask(c).status_code == 503


def test_the_live_check_script_passes_offline_with_fake_clients():
    from evals.api.run_failover_live import run

    out = run(offline=True, max_usd=0.05)
    assert out["passed"] and out["total_usd"] == 0.0 and [r["model"] for r in out["rows"]] == ["fake:backup", "fake:backup"]
