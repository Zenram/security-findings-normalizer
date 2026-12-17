"""HW4 step 2: per-stage timings in the response, and the eval runner's per-task faults and limits."""

from __future__ import annotations

from types import SimpleNamespace

from src.agent.config import Limits
from src.agent.faults import FaultInjector
from src.agent.memory import MemoryStore
from src.mcp_server.store import FindingsStore
from src.service.deps import get_model
from src.service.runner import run_agent_sync, stage_timings
from src.service.settings import Principal
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply
from tests.service_helpers import KEY_SECURITY, make_client

H = {"Authorization": f"Bearer {KEY_SECURITY}"}
STAGES = {"guard", "cache", "setup", "model", "retrieval", "tools", "other"}


def state(**kw):
    base = dict(retriever=FakeRetriever(), store=FindingsStore(), memory=MemoryStore(None),
                limits=Limits.from_env(), system_version="v3", tools_version="v5")
    base.update(kw)
    return SimpleNamespace(**base)


PRINCIPAL = Principal(key_id="abcd1234", team="security", user="anna")


def test_stage_timings_regroups_the_trace_and_the_rest_is_other():
    trace = {"seconds": 1.0, "service_setup_ms": 12.0,
             "steps": [{"latency": 0.3}, {"latency": 0.2}],
             "tool_calls": [{"name": "search_corpus", "ms": 100}, {"name": "list_findings", "ms": 50},
                            {"name": "search_corpus", "ms": 20}]}
    s = stage_timings(trace, cache_ms=3.0)
    assert s == {"cache": 3.0, "setup": 12.0, "model": 500.0, "retrieval": 120.0, "tools": 50.0, "other": 330.0}


def test_stage_timings_never_goes_negative():
    trace = {"seconds": 0.1, "steps": [{"latency": 0.5}], "tool_calls": []}
    assert stage_timings(trace)["other"] == 0.0


def test_a_miss_reports_every_stage_and_a_hit_only_the_cache():
    def model():
        return ScriptedModel([reply(calls=[("search_corpus", {"query": "owasp"})]), reply(content="Least privilege [data/corpus/standard/HIPAA.md#3]")])

    with make_client(retriever=FakeRetriever()) as c:
        c.app.dependency_overrides[get_model] = model
        miss = c.post("/ask", json={"question": "what is A01?"}, headers=H).json()
        c.app.dependency_overrides[get_model] = lambda: ScriptedModel([])      # a second model call would fail
        hit = c.post("/ask", json={"question": "what is A01?"}, headers=H).json()
    assert miss["cache"] == "miss" and set(miss["stages_ms"]) == STAGES
    assert miss["stages_ms"]["model"] > 0 and miss["stages_ms"]["retrieval"] >= 0
    assert hit["cache"] == "hit" and set(hit["stages_ms"]) == {"guard", "cache"}


def test_the_stage_numbers_do_not_leak_into_the_cache_payload():
    from src.service.cache import to_payload
    from src.service.schemas import AskResponse
    resp = AskResponse(trace_id="t", answer="a", stop="answered", model="m", tokens_in=1, tokens_out=1, usd=0.0,
                       seconds=0.1, steps=1, tools_used=[], stages_ms={"model": 5.0})
    assert "stages_ms" not in to_payload(resp)


def test_faults_are_passed_to_the_agent():
    model = ScriptedModel([reply(calls=[("find_by_cve", {"cve_id": "CVE-2022-0847"})]), reply(content="I could not find it.")])
    trace = run_agent_sync(state(), PRINCIPAL, model, "q", faults=FaultInjector("find_by_cve:http503*1"))
    assert trace["faults_fired"] == [{"tool": "find_by_cve", "fault": "http503"}]


def test_no_faults_by_default():
    model = ScriptedModel([reply(content="hello")])
    assert run_agent_sync(state(), PRINCIPAL, model, "hi")["faults_fired"] == []


def test_a_per_call_limit_replaces_the_app_limit():
    model = ScriptedModel([reply(calls=[("find_by_cve", {"cve_id": "CVE-2022-0847"})])] * 5)
    tight = Limits(**{**Limits.from_env().as_dict(), "max_steps": 1})
    trace = run_agent_sync(state(), PRINCIPAL, model, "q", limits=tight)
    assert trace["stop"] == "max_steps"
