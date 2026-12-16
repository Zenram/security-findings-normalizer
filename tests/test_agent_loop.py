"""The agent loop with a scripted model: limits, stop reasons, trace shape, message plumbing."""

import json

from src.agent.config import Limits, today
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


def test_empty_model_reply_is_never_treated_as_an_answer():
    # first run, s04: an empty reply ended the run. One retry now; two in a row is a model_error that
    # names the provider's finish_reason so the cause can be diagnosed.
    _, go = agent([reply(content="  ", finish="length"), reply(content=None, finish="length")])
    t = go()
    assert t["stop"] == "model_error" and t["answer"] is None and t["empty_replies"] == 2
    assert "finish_reason=length" in t["stop_detail"]


def test_one_empty_reply_is_retried_and_the_empty_message_is_not_kept_in_the_history():
    model, go = agent([reply(content="", finish="other"), reply("Real answer.")])
    t = go()
    assert t["stop"] == "answered" and t["answer"] == "Real answer." and t["empty_replies"] == 1
    assert len(t["steps"]) == 2 and t["tokens_in"] == 200                    # the retry is paid for and counted
    assert [m["role"] for m in model.seen[1]] == ["system", "user"]            # no empty assistant turn was added


def test_retry_after_an_empty_reply_still_obeys_the_step_limit():
    _, go = agent([reply(content=""), reply("never reached")], Limits(max_steps=1))
    t = go()
    assert t["stop"] == "max_steps" and t["answer"] is None


def test_empty_reply_retries_can_be_switched_off():
    _, go = agent([reply(content="")], Limits(max_empty_replies=0))
    assert go()["stop"] == "model_error"


def test_finish_reason_is_saved_for_every_step():
    _, go = agent([reply(calls=[("list_findings", {"limit": 1})], finish="tool_calls"), reply("ok", finish="stop")])
    assert [s["finish_reason"] for s in go()["steps"]] == ["tool_calls", "stop"]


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


# ---------------------------------------------------------------- token accounting (hidden reasoning tokens)

class _Usage:
    def __init__(self, prompt, completion, total=None):
        self.prompt_tokens, self.completion_tokens, self.total_tokens = prompt, completion, total


def test_hidden_reasoning_tokens_are_counted_as_output():
    from src.agent.llm import _token_usage
    # measured against the real API: cap 1024 -> completion_tokens 124, total 1051, prompt 31
    assert _token_usage(_Usage(31, 124, 1051)) == (31, 1020, 896)
    assert _token_usage(_Usage(31, 124, None)) == (31, 124, 0)          # provider reports no total: no guessing
    assert _token_usage(_Usage(31, 124, 100)) == (31, 124, 0)           # inconsistent total never lowers the count
    assert _token_usage(None) == (0, 0, 0)


def test_openai_compat_client_uses_total_minus_prompt_and_the_configured_cap():
    from src.agent.llm import OpenAICompatChatModel

    class Msg:
        content, tool_calls = "hi", None

    class Choice:
        message, finish_reason = Msg(), "length"

    class Resp:
        choices, usage = [Choice()], _Usage(40, 10, 640)

    seen = {}

    class Completions:
        def create(self, **kw):
            seen.update(kw)
            return Resp()

    class Chat:
        completions = Completions()

    class Client:
        chat = Chat()

        def with_options(self, **kw):
            return self

    m = OpenAICompatChatModel("m", "http://x", "k", name="t", price_in_per_1k=0.001, price_out_per_1k=0.01)
    m.client = Client()
    r = m.chat([{"role": "user", "content": "q"}])
    assert (r.tokens_in, r.tokens_out, r.tokens_reasoning, r.finish_reason) == (40, 600, 590, "length")
    assert seen["max_tokens"] >= 4096 and m.cost(r.tokens_in, r.tokens_out) == 0.04 / 1000 * 1 + 0.006


def test_a_truncated_reply_fails_the_not_truncated_check():
    from evals.agent.checks import check_task
    tr = {"answer": "cut off mid sen", "stop": "answered", "tool_calls": [], "partial": None, "messages": [],
          "steps": [{"finish_reason": "length"}]}
    r = check_task({}, tr, [], set(), 0)
    assert "not_truncated" in r["failed"] and not r["pass"]
    tr["steps"] = [{"finish_reason": "stop"}]
    assert check_task({}, tr, [], set(), 0)["pass"]


def test_repeating_a_side_effect_call_does_not_trip_the_repeat_guard_but_repeating_a_read_still_does(tmp_path):
    from src.agent.guard import CONFIRM, Guard
    from src.agent.tickets import TicketStore
    args = {"finding_id": "aspm__ox_issues_active_sanitized__row1:0", "subject": "Add antiforgery token to the POST action",
            "description": "Add an antiforgery token to the POST action.", "priority": "high",
            "due_date": today(), "assignee_team": "Dev"}
    ctx = ToolContext(caller="security", store=STORE, retriever_factory=lambda: FakeRetriever(), tickets=TicketStore(tmp_path))
    desc = load_descriptors("v3")
    tb = select_tools(build_toolbox(ctx), desc)
    guard = Guard(CONFIRM, confirm=lambda n, a: True)
    model = ScriptedModel([reply(calls=[("create_ticket_draft", args)]), reply(calls=[("create_ticket_draft", args)]),
                           reply("One ticket exists.")])
    t = run_agent(model, "q", tb, tool_specs(desc, tb), "SYS", Limits(backoff_base=0), guard=guard, sleep=lambda s: None)
    assert t["stop"] == "answered" and t["answer"] == "One ticket exists."
    assert [c["side_effect"] for c in t["tool_calls"]] == [True, True] and TicketStore(tmp_path).count() == 1
    # a read repeated is still a loop
    reads = [reply(calls=[("find_by_cve", {"cve_id": "CVE-2025-15467"})]) for _ in range(3)]
    _, go = agent(reads)
    assert go()["stop"] == "repeat"
