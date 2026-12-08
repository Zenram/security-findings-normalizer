"""The executor: validation, retry policy, timeouts, result validation. No model involved."""

import json
import time

from pydantic import BaseModel, ConfigDict

from src.agent.config import Limits
from src.agent.executor import Block, execute_tool
from src.agent.tools import Tool, ToolAccessDenied, ToolError, ToolNotFound, TransientError


class In(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


def tool(fn, retry_safe=True, side_effect=False, name="t"):
    return {name: Tool(name, In, Out, fn, retry_safe=retry_safe, side_effect=side_effect)}


LIM = Limits(max_retries=2, backoff_base=0.5, tool_timeout=1.0)


def run(tb, args='{"n": 1}', limits=LIM, sleeps=None, **kw):
    sleeps = [] if sleeps is None else sleeps
    r = execute_tool("t", args, tb, limits, sleep=sleeps.append, **kw)
    return r, sleeps


def test_ok_result_is_validated_json_text():
    r, _ = run(tool(lambda a: {"value": a.n * 2}))
    assert r["status"] == "ok" and json.loads(r["result"]) == {"value": 2} and r["attempts"] == 1


def test_unknown_tool_lists_available_tools_and_does_not_raise():
    r = execute_tool("nope", "{}", tool(lambda a: {"value": 1}), LIM)
    assert r["status"] == "unknown_tool" and "Available tools: t" in r["result"]


def test_broken_json_arguments():
    r, _ = run(tool(lambda a: {"value": 1}), args="{n: 1")
    assert r["status"] == "invalid_args" and r["result"].startswith("ERROR:") and "not valid JSON" in r["result"]


def test_non_object_arguments_and_empty_arguments():
    tb = tool(lambda a: {"value": 1})
    assert run(tb, args="[1,2]")[0]["status"] == "invalid_args"
    r, _ = run(tb, args="")                       # missing required field n
    assert r["status"] == "invalid_args" and "n:" in r["result"]


def test_wrong_type_and_extra_field_are_explained_to_the_model():
    tb = tool(lambda a: {"value": 1})
    r, _ = run(tb, args='{"n": "twenty"}')
    assert r["status"] == "invalid_args" and "n:" in r["result"] and "Fix the arguments" in r["result"]
    assert run(tb, args='{"n": 1, "who": "admin"}')[0]["status"] == "invalid_args"


def test_tool_exception_becomes_an_error_record_not_a_crash():
    def boom(a):
        raise ZeroDivisionError("kaboom")
    r, sleeps = run(tool(boom))
    assert r["status"] == "error" and "ZeroDivisionError" in r["result"] and sleeps == []


def test_denied_and_not_found_are_distinct_statuses_without_retry():
    def deny(a):
        raise ToolAccessDenied("not yours")

    def missing(a):
        raise ToolNotFound("no such id")
    d, s1 = run(tool(deny))
    m, s2 = run(tool(missing))
    assert d["status"] == "denied" and "ACCESS DENIED" in d["result"] and d["attempts"] == 1
    assert m["status"] == "not_found" and "NOT FOUND" in m["result"]
    assert s1 == s2 == []


def test_plain_tool_error():
    def bad(a):
        raise ToolError("bad state")
    assert run(tool(bad))[0]["status"] == "error"


def test_transient_failure_is_retried_with_backoff_for_retry_safe_tools():
    calls = {"n": 0}

    def flaky(a):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("http_503")
        return {"value": 7}
    r, sleeps = run(tool(flaky))
    assert r["status"] == "ok" and r["attempts"] == 3 and calls["n"] == 3
    assert sleeps == [0.5, 1.0]                       # exponential backoff


def test_retries_are_capped_then_service_unavailable_honestly():
    calls = {"n": 0}

    def down(a):
        calls["n"] += 1
        raise TransientError("http_503")
    r, sleeps = run(tool(down))
    assert calls["n"] == 3 and r["status"] == "service_unavailable" and r["attempts"] == 3
    assert "SERVICE UNAVAILABLE" in r["result"] and "Do not guess" in r["result"] and r["fault"] == "http_503"
    assert sleeps == [0.5, 1.0]


def test_non_retry_safe_tool_is_never_retried_and_outcome_is_unknown():
    calls = {"n": 0}

    def commit_then_die(a):
        calls["n"] += 1
        raise TransientError("timeout")
    r, sleeps = run(tool(commit_then_die, retry_safe=False, side_effect=True), guard=lambda t, a: None)
    assert calls["n"] == 1 and sleeps == []
    assert r["status"] == "unknown_outcome" and "UNKNOWN" in r["result"] and "not retried" in r["result"]


def test_slow_tool_times_out_and_is_reported():
    lim = Limits(max_retries=0, tool_timeout=0.05)
    t0 = time.perf_counter()
    r, _ = run(tool(lambda a: (time.sleep(1.0), {"value": 1})[1]), limits=lim)
    assert time.perf_counter() - t0 < 0.5
    assert r["status"] == "service_unavailable" and r["fault"] == "timeout"


def test_request_deadline_shortens_the_tool_timeout():
    lim = Limits(max_retries=0, tool_timeout=5.0)
    t0 = time.perf_counter()
    r, _ = run(tool(lambda a: (time.sleep(1.0), {"value": 1})[1]), limits=lim, remaining_seconds=0.05)
    assert time.perf_counter() - t0 < 0.5 and r["status"] == "service_unavailable"


def test_api_format_change_is_visible_not_a_silent_none():
    renamed = lambda a: {"val": 3}                       # `value` renamed upstream
    r, sleeps = run(tool(renamed))
    assert r["status"] == "invalid_output" and "value" in r["result"] and "unexpected format" in r["result"]
    assert sleeps == []                                  # a changed format is not retried
    extra = lambda a: {"value": 3, "surprise": 1}
    assert run(tool(extra))[0]["status"] == "invalid_output"
    assert run(tool(lambda a: None))[0]["status"] == "invalid_output"


def test_guard_block_stops_the_call_before_it_runs():
    called = []
    tb = tool(lambda a: called.append(1) or {"value": 1}, side_effect=True, retry_safe=False)
    r, _ = run(tb, guard=lambda t, a: Block("blocked", "NOT DONE: needs a human"))
    assert r["status"] == "blocked" and r["result"].startswith("NOT DONE") and called == []


def test_faults_hook_wraps_the_real_call():
    class Faults:
        def run(self, tool_, call):
            raise TransientError("http_429")
    r, sleeps = run(tool(lambda a: {"value": 1}), faults=Faults())
    assert r["status"] == "service_unavailable" and r["fault"] == "http_429" and len(sleeps) == 2


def test_side_effect_tool_without_a_guard_is_blocked_fail_closed():
    called = []
    tb = tool(lambda a: called.append(1) or {"value": 1}, side_effect=True, retry_safe=False)
    r, _ = run(tb)                                     # no guard passed at all
    assert r["status"] == "blocked" and "no confirmation channel" in r["result"] and called == []


def test_precheck_failure_returns_before_the_guard_is_asked():
    asked = []

    def denied(a):
        raise ToolAccessDenied("not visible")
    t = Tool("t", In, Out, lambda a: {"value": 1}, retry_safe=False, side_effect=True, precheck=denied)
    r, _ = run({"t": t}, guard=lambda tool_, a: asked.append(1))
    assert r["status"] == "denied" and asked == []


def test_oversized_result_is_refused_not_shown_and_not_retried():
    # first run, m02: one 93k character result cost $0.117 and overshot every budget before a check could fire
    big = lambda a: {"value": 1, "pad": "x" * 50}
    class Wide(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int
        pad: str
    calls = []
    t = {"t": Tool("t", In, Wide, lambda a: calls.append(1) or {"value": 1, "pad": "x" * 500}, retry_safe=True)}
    r, sleeps = run(t, limits=Limits(max_result_chars=200, backoff_base=0))
    assert r["status"] == "result_too_large" and "NOT shown" in r["result"] and "Narrow the request" in r["result"]
    assert "xxxx" not in r["result"] and calls == [1] and sleeps == []           # nothing leaked, nothing retried
    ok, _ = run(t, limits=Limits(max_result_chars=2000, backoff_base=0))
    assert ok["status"] == "ok"
