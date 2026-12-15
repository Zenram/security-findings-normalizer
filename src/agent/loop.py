"""The agent loop (lesson 11, adapted): model -> tool calls -> results -> model ... -> answer.

Hand-written on purpose (hm3_plan AD2): the limits, guard and trace ARE the graded
behaviour, and a framework would hide exactly the part that has to be visible.

`run_agent` never raises for model/tool problems. It always returns a JSON-serialisable
trace with exactly one stop reason; when the stop is not `answered`, `trace["answer"]`
is None and `trace["partial"]` carries what was gathered so far.
"""

from __future__ import annotations

import copy
import json
import time
from typing import Callable

from src.agent.config import STOP_ANSWERED, STOP_AWAITING_CONFIRMATION, STOP_MODEL_ERROR, Limits
from src.agent.executor import execute_tool
from src.agent.limits import check_limits
from src.agent.llm import ChatModel, ModelCallError, assistant_message
from src.agent.tools import Tool


def _collect_ids(obj, found: list[str]) -> None:
    """Source ids a tool result contained (chunk ids, finding ids), in order, unique."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("chunk_id", "finding_id") and isinstance(v, str) and v not in found:
                found.append(v)
            else:
                _collect_ids(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _collect_ids(v, found)


def sources_seen(tool_calls: list[dict]) -> list[str]:
    found: list[str] = []
    for c in tool_calls:
        if c["status"] == "ok":
            try:
                _collect_ids(json.loads(c["result"]), found)
            except json.JSONDecodeError:
                pass
    return found


def _partial(trace: dict) -> dict:
    ok = [c for c in trace["tool_calls"] if c["status"] == "ok"]
    return {
        "message": (f"I stopped before finishing ({trace['stop']}: {trace['stop_detail']}). "
                    f"This is a partial result: {len(ok)} tool call(s) succeeded."),
        "tool_calls_ok": [f"{c['name']}({c['args']})" for c in ok],
        "sources_seen": sources_seen(trace["tool_calls"]),
    }


def _public_messages(messages: list[dict]) -> list[dict]:
    """Messages for the saved trace: provider signatures (huge base64) removed."""
    out = copy.deepcopy(messages)
    for m in out:
        for tc in m.get("tool_calls", []) or []:
            tc.pop("extra_content", None)
    return out


MAX_CRITIC_RETRIES = 1     # one automatic correction request per answer, then the answer goes out as is


def run_agent(model: ChatModel, question: str, toolbox: dict[str, Tool], specs: list[dict],
              system: str, limits: Limits, *, guard=None, faults=None,
              history: list[dict] | None = None,
              critic: Callable[[str, list[dict]], str | None] | None = None,
              clock: Callable[[], float] = time.monotonic,
              sleep: Callable[[float], None] = time.sleep) -> dict:
    """`history` = earlier user/assistant turns of this conversation (already budgeted by the caller);
    `critic(answer, tool_calls)` returns None or a correction message (see critic.py)."""
    started = clock()
    messages: list[dict] = [{"role": "system", "content": system}, *(history or []),
                            {"role": "user", "content": question}]
    trace: dict = {
        "question": question, "answer": None, "stop": None, "stop_detail": "",
        "model": model.name, "limits": limits.as_dict(),
        "steps": [], "tool_calls": [], "tokens_in": 0, "tokens_out": 0,
        "usd": 0.0, "usd_known": True, "seconds": 0.0, "partial": None, "pending_action": None,
        "empty_replies": 0, "messages": [], "critic": [], "history_messages": len(history or []),
    }

    def elapsed() -> float:
        return clock() - started

    def finish(stop: str, detail: str = "", answer: str | None = None) -> dict:
        trace.update(stop=stop, stop_detail=detail, answer=answer, seconds=round(elapsed(), 3))
        if stop != STOP_ANSWERED:
            trace["partial"] = _partial(trace)
        trace["messages"] = _public_messages(messages)
        return trace

    while True:
        halt = check_limits(trace, limits, elapsed())
        if halt:
            return finish(*halt)

        failure = None
        try:
            reply = model.chat(messages, specs, timeout=max(limits.max_seconds - elapsed(), 1.0))
        except ModelCallError as e:
            if e.reply is None:
                return finish(STOP_MODEL_ERROR, str(e))
            reply = e.reply
            failure = str(e)

        cost = model.cost(reply.tokens_in, reply.tokens_out) if reply.usage_known else None
        trace["tokens_in"] += reply.tokens_in
        trace["tokens_out"] += reply.tokens_out
        if cost is None:
            trace["usd"], trace["usd_known"] = None, False
        elif trace["usd"] is not None:
            trace["usd"] = round(trace["usd"] + cost, 6)

        step_no = len(trace["steps"]) + 1
        trace["steps"].append({
            "step": step_no, "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out,
            "tokens_reasoning": reply.tokens_reasoning, "latency": round(reply.latency, 3), "content": reply.content,
            "finish_reason": reply.finish_reason,      # kept so an empty reply can be explained (first run, s04)
            "tool_calls": [{"id": c.id, "name": c.name, "args": c.arguments} for c in reply.tool_calls],
        })
        if failure is not None:
            return finish(STOP_MODEL_ERROR, failure)

        if not reply.tool_calls and not (reply.content or "").strip():
            # An empty reply is not an answer. Retry (it costs a step and tokens, both limited); the empty
            # assistant message is NOT added to the history so it cannot teach the model to stay silent.
            trace["empty_replies"] += 1
            if trace["empty_replies"] > limits.max_empty_replies:
                return finish(STOP_MODEL_ERROR, f"the model returned an empty reply {trace['empty_replies']} time(s) "
                                                f"(finish_reason={reply.finish_reason})")
            continue

        messages.append(assistant_message(reply))
        if not reply.tool_calls:
            answer = reply.content.strip()
            verdict = critic(answer, trace["tool_calls"]) if critic else None
            if verdict and len(trace["critic"]) < MAX_CRITIC_RETRIES:
                # The answer is NOT shown yet: send one automatic correction request and let the model retry.
                trace["critic"].append({"step": step_no, "message": verdict, "rejected_answer": answer})
                messages.append({"role": "user", "content": f"[automatic check, not from the user] {verdict}"})
                continue
            return finish(STOP_ANSWERED, answer=answer)

        for call in reply.tool_calls:
            remaining = limits.max_seconds - elapsed()
            if len(trace["tool_calls"]) >= limits.max_tool_calls:
                record = {"name": call.name, "args": call.arguments, "status": "skipped", "ms": 0, "attempts": 0,
                          "result": "NOT DONE: the tool-call budget for this request is used up."}
            elif remaining <= 0:
                record = {"name": call.name, "args": call.arguments, "status": "skipped", "ms": 0, "attempts": 0,
                          "result": "NOT DONE: the time limit for this request is used up."}
            else:
                record = execute_tool(call.name, call.arguments, toolbox, limits, guard=guard,
                                      faults=faults, remaining_seconds=remaining, sleep=sleep)
            tool = toolbox.get(call.name)
            record.update(step=step_no, id=call.id, side_effect=bool(tool and tool.side_effect),
                          via=tool.via if tool else None)
            trace["tool_calls"].append(record)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": record["result"]})

        # A side effect needs a person and none is attached (API / batch use): stop here and
        # hand the pending action back instead of letting the model improvise around it.
        waiting = [c for c in trace["tool_calls"] if c["step"] == step_no and c["status"] == "needs_confirmation"]
        if waiting:
            trace["pending_action"] = {"tool": waiting[0]["name"], "args": waiting[0]["args"]}
            return finish(STOP_AWAITING_CONFIRMATION, f"{waiting[0]['name']} needs a person's approval")
