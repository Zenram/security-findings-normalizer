"""The agent loop with a scripted model: limits, stop reasons, trace shape, message plumbing."""

import json

from src.agent.config import Limits
from src.agent.loop import run_agent
from src.agent.registry import load_descriptors, select_tools, tool_specs
from src.agent.tools import ToolContext, build_toolbox
from src.mcp_server.store import FindingsStore
from tests.agent_fakes import FakeRetriever, ScriptedModel, model_error, reply

STORE = FindingsStore()


def agent(script, limits=None, caller="security", hits=None, **model_kw):
    ctx = ToolContext(caller=caller, store=STORE, retriever_factory=lambda: FakeRetriever(hits))
    desc = load_descriptors("v1")
    tb = select_tools(build_toolbox(ctx), desc)
    model = ScriptedModel(script, **model_kw)
    lim = limits or Limits(backoff_base=0)
    return model, lambda q="question?", **kw: run_agent(
        model, q, tb, tool_specs(desc, tb), "SYSTEM", lim, sleep=lambda s: None, **kw)


def test_answer_without_tools():
    model, go = agent([reply("Hello!")])
    t = go("hi")
    assert t["stop"] == "answered" and t["answer"] == "Hello!" and t["partial"] is None
    assert len(t["steps"]) == 1 and t["tool_calls"] == [] and t["tokens_in"] == 100 and t["tokens_out"] == 20
    assert [m["role"] for m in t["messages"]] == ["system", "user", "assistant"]


def test_tool_call_then_answer_feeds_results_back_with_matching_ids():
    model, go = agent([reply(calls=[("find_by_cve", {"cve_id": "CVE-2022-0847"})]), reply("DevOps owns it.")])
    t = go("who has CVE-2022-0847?")
    assert t["stop"] == "answered" and len(t["steps"]) == 2 and len(t["tool_calls"]) == 1
    call = t["tool_calls"][0]
    assert call["status"] == "ok" and call["step"] == 1 and call["name"] == "find_by_cve"
    tool_msg = [m for m in model.seen[1] if m["role"] == "tool"][0]
    assert tool_msg["tool_call_id"] == call["id"] and "linpeas__linpeas_alpine_3.20_sanitized:2" in tool_msg["content"]


def test_provider_extras_are_echoed_back_but_stripped_from_the_saved_trace():
    sig = {"google": {"thought_signature": "SIG"}}
    model, go = agent([reply(calls=[("list_findings", {"limit": 1})], extra=sig), reply("done")])
    t = go()
    sent = [m for m in model.seen[1] if m["role"] == "assistant"][0]
    assert sent["tool_calls"][0]["extra_content"] == sig                    # Gemini 3 needs this or HTTP 400
    assert "extra_content" not in json.dumps(t["messages"])                 # but traces stay small/clean
    json.dumps(t)                                                           # whole trace is JSON-serialisable


def test_parallel_tool_calls_all_get_a_tool_message():
    model, go = agent([reply(calls=[("list_findings", {"limit": 1}), ("find_by_cve", {"cve_id": "CVE-2025-15467"})]),
                       reply("ok")])
    t = go()
    ids = [c["id"] for c in t["steps"][0]["tool_calls"]]
    tool_ids = [m["tool_call_id"] for m in model.seen[1] if m["role"] == "tool"]
    assert tool_ids == ids and len(ids) == 2


def test_step_limit_stops_with_partial_result_not_an_endless_loop():
    # a model that never stops calling tools (different args each time, so it is not a repeat)
    script = [reply(calls=[("list_findings", {"limit": n})]) for n in range(1, 20)]
    model, go = agent(script, Limits(max_steps=3, max_tool_calls=50, backoff_base=0))
    t = go("check everything")
    assert t["stop"] == "max_steps" and t["answer"] is None and len(t["steps"]) == 3
    assert t["partial"]["sources_seen"] and "partial result" in t["partial"]["message"]
    assert len(model.script) == 19 - 3                                      # the 4th call never happened


def test_repeat_of_the_same_call_stops_the_loop():
    script = [reply(calls=[("find_by_cve", {"cve_id": "CVE-2025-15467"})]) for _ in range(5)]
    model, go = agent(script)
    t = go()
    assert t["stop"] == "repeat" and len(t["steps"]) == 2 and "find_by_cve" in t["stop_detail"]


def test_repeat_ignores_key_order_and_spacing():
    script = [reply(calls=[("list_findings", '{"severity": "high", "limit": 2}')]),
              reply(calls=[("list_findings", '{"limit":2,"severity":"high"}')]), reply("x")]
    _, go = agent(script)
    assert go()["stop"] == "repeat"


def test_token_budget():
    model, go = agent([reply(calls=[("list_findings", {"limit": 1})], tin=9000, tout=1000), reply("never")],
                      Limits(max_tokens=10_000))
    t = go()
    assert t["stop"] == "budget_tokens" and t["answer"] is None and len(t["steps"]) == 1


def test_dollar_budget_enforced_when_price_known():
    model, go = agent([reply(calls=[("list_findings", {"limit": 1})], tin=10_000, tout=1_000), reply("never")],
                      Limits(max_usd=0.05), price_in_per_1k=0.005, price_out_per_1k=0.01)
    t = go()                                   # 10 * 0.005 + 1 * 0.01 = $0.06 >= $0.05 limit
    assert t["stop"] == "budget_usd" and t["usd"] == 0.06 and t["usd_known"] is True and t["answer"] is None


def test_unknown_price_means_no_usd_figure_not_an_invented_one():
    model, go = agent([reply("hi")])                      # ScriptedModel has no prices
    t = go()
    assert t["usd"] is None and t["usd_known"] is False and t["stop"] == "answered"


def test_wall_clock_timeout():
    ticks = iter([0, 0, 0, 100, 100, 100, 100])           # time jumps past the 60 s limit after step 1
    model, go = agent([reply(calls=[("list_findings", {"limit": 1})]), reply("never")])
    t = go(clock=lambda: next(ticks))
    assert t["stop"] == "timeout" and t["answer"] is None


def test_tool_call_budget_skips_the_extra_calls_in_one_step():
    script = [reply(calls=[("list_findings", {"limit": 1}), ("list_findings", {"limit": 2}),
                           ("list_findings", {"limit": 3})]), reply("never")]
    model, go = agent(script, Limits(max_tool_calls=2, backoff_base=0))
    t = go()
    assert [c["status"] for c in t["tool_calls"]] == ["ok", "ok", "skipped"]
    assert "budget" in t["tool_calls"][2]["result"] and t["stop"] == "max_tool_calls"


def test_model_api_failure_is_a_stop_reason_not_an_exception():
    model, go = agent([model_error("unavailable")])
    t = go()
    assert t["stop"] == "model_error" and "unavailable" in t["stop_detail"] and t["answer"] is None


def test_empty_model_reply_is_not_treated_as_an_answer():
    _, go = agent([reply(content="  ")])
    assert go()["stop"] == "model_error"


def test_model_can_recover_from_bad_arguments_because_it_sees_the_error_text():
    script = [reply(calls=[("get_finding", {"finding_id": "../../etc/passwd"})]),
              reply(calls=[("list_findings", {"limit": 1})]), reply("recovered")]
    model, go = agent(script)
    t = go()
    assert [c["status"] for c in t["tool_calls"]] == ["invalid_args", "ok"] and t["answer"] == "recovered"
    err = [m for m in model.seen[1] if m["role"] == "tool"][0]["content"]
    assert err.startswith("ERROR: invalid arguments for get_finding")


def test_access_denial_is_visible_in_trace_and_to_the_model():
    script = [reply(calls=[("get_finding", {"finding_id": "linpeas__linpeas_alpine_3.20_sanitized:2"})]),
              reply("You do not have access.")]
    model, go = agent(script, caller="data")
    t = go()
    assert t["tool_calls"][0]["status"] == "denied" and t["stop"] == "answered"
    assert "ACCESS DENIED" in [m for m in model.seen[1] if m["role"] == "tool"][0]["content"]


def test_corpus_search_result_exposes_citable_chunk_ids_in_partial_sources():
    model, go = agent([reply(calls=[("search_corpus", {"query": "least privilege"})]), reply("never")],
                      Limits(max_steps=1))
    t = go()
    assert t["stop"] == "max_steps" and t["partial"]["sources_seen"] == ["data/corpus/standard/HIPAA.md#3"]
