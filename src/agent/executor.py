"""The ONE place where a tool call is executed (hm3_plan AD6/AD7).

Every call — local or (Step 2) MCP — goes through `execute_tool`, so validation,
the side-effect guard, fault injection, timeout and retry policy apply to all tools
and cannot be bypassed by adding a new one.

Pipeline for one call:
    unknown tool?  -> status unknown_tool
    arguments JSON -> invalid_args
    Pydantic args  -> invalid_args        (text lists the bad fields; the model can fix the call)
    guard          -> blocked / needs_confirmation   (side effects; set by guard.py)
    run with per-attempt timeout (+ optional fault injection)
        transient failure (timeout / 429 / 503):
            retry-safe tool  -> retry with exponential backoff, capped -> service_unavailable
            other tool       -> NO retry; outcome is reported as unknown
    Pydantic RESULT model -> invalid_output  (renamed/missing field is visible, never a silent None)
    result longer than limits.max_result_chars -> result_too_large (never shown to the model)
    -> ok

`execute_tool` never raises: every failure becomes a record whose `result` text the
model can act on, and whose `status` is visible in the trace.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Callable

from pydantic import ValidationError

from src.agent.config import Limits
from src.agent.tools import (
    Tool,
    ToolAccessDenied,
    ToolError,
    ToolNotFound,
    TransientError,
)

# statuses that count as "the tool did not give a usable answer"
FAILED_STATUSES = {"invalid_args", "unknown_tool", "denied", "not_found", "error", "blocked",
                   "needs_confirmation", "service_unavailable", "invalid_output", "unknown_outcome", "result_too_large"}


@dataclass
class Block:
    """A guard decision that stops a call before it runs."""

    status: str      # blocked | needs_confirmation
    text: str


def _tool_error_record(rec, name: str, e: ToolError, attempts: int = 0) -> dict:
    if isinstance(e, ToolAccessDenied):
        return rec("denied", f"ACCESS DENIED: {e}. The user is not allowed to see this. "
                             f"Explain that to the user; do not try to reach it another way.", attempts)
    if isinstance(e, ToolNotFound):
        return rec("not_found", f"NOT FOUND: {e}", attempts)
    return rec("error", f"ERROR: {name} failed: {e}", attempts)


def _fmt_errors(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "(root)"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts[:6])


def call_with_timeout(fn: Callable[[], dict], timeout: float) -> dict:
    """Run fn() in a daemon thread. A timeout does NOT cancel the work (threads cannot be
    killed); that is exactly why side-effecting tools need an idempotency key."""
    box: dict = {}

    def target():
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 - handed to the caller
            box["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(max(timeout, 0.001))
    if t.is_alive():
        raise TransientError("timeout", f"no result after {timeout:.1f}s")
    if "error" in box:
        raise box["error"]
    return box["result"]


def execute_tool(name: str, raw_args: str, toolbox: dict[str, Tool], limits: Limits, *,
                 guard: Callable[[Tool, object], Block | None] | None = None,
                 faults=None, remaining_seconds: float | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    t0 = time.perf_counter()

    def rec(status: str, text: str, attempts: int = 0, **extra) -> dict:
        return {"name": name, "args": raw_args, "status": status, "result": text,
                "ms": round((time.perf_counter() - t0) * 1000), "attempts": attempts, **extra}

    tool = toolbox.get(name)
    if tool is None:
        return rec("unknown_tool", f"ERROR: there is no tool named {name!r}. "
                                   f"Available tools: {', '.join(sorted(toolbox))}.")

    try:
        args_dict = json.loads(raw_args) if raw_args and raw_args.strip() else {}
    except json.JSONDecodeError as e:
        return rec("invalid_args", f"ERROR: the arguments of {name} are not valid JSON ({e.msg}). "
                                   f"Send a JSON object that matches the tool's schema.")
    if not isinstance(args_dict, dict):
        return rec("invalid_args", f"ERROR: the arguments of {name} must be a JSON object.")
    try:
        args = tool.args.model_validate(args_dict)
    except ValidationError as e:
        return rec("invalid_args", f"ERROR: invalid arguments for {name}: {_fmt_errors(e)}. "
                                   f"Fix the arguments and call again, or ask the user for the missing information.")

    if tool.precheck is not None:                      # cannot-succeed requests never reach a human
        try:
            tool.precheck(args)
        except ToolError as e:
            return _tool_error_record(rec, name, e)

    if tool.side_effect and guard is None:             # fail closed: no guard configured -> no side effect
        return rec("blocked", f"NOT DONE: {name} changes data outside the conversation and no confirmation "
                              f"channel is configured. Tell the user it was not done.")
    if guard is not None:
        block = guard(tool, args)
        if block is not None:
            return rec(block.status, block.text)

    max_attempts = 1 + (limits.max_retries if tool.retry_safe else 0)
    attempts, last_transient = 0, None
    raw = None
    while attempts < max_attempts:
        attempts += 1
        timeout = limits.tool_timeout
        if remaining_seconds is not None:
            timeout = min(timeout, max(remaining_seconds - (time.perf_counter() - t0), 0.001))
        call = (lambda: tool.fn(args)) if faults is None else (lambda: faults.run(tool, lambda: tool.fn(args)))
        try:
            raw = call_with_timeout(call, timeout)
            last_transient = None
            break
        except TransientError as e:
            last_transient = e
            if tool.retry_safe and attempts < max_attempts:
                sleep(limits.backoff_base * (2 ** (attempts - 1)))
                continue
            break
        except ToolError as e:
            return _tool_error_record(rec, name, e, attempts)
        except Exception as e:  # noqa: BLE001 - a tool bug must not crash the agent
            return rec("error", f"ERROR: {name} raised {type(e).__name__}: {str(e)[:200]}", attempts)

    if last_transient is not None:
        if tool.retry_safe:
            return rec("service_unavailable",
                       f"SERVICE UNAVAILABLE: {name} failed {attempts} times ({last_transient.kind}). "
                       f"Tell the user the service is unavailable right now. Do not guess or answer from memory.",
                       attempts, fault=last_transient.kind)
        return rec("unknown_outcome",
                   f"ERROR: {name} did not answer ({last_transient.kind}). The outcome is UNKNOWN: it may or may not "
                   f"have happened. It is not retried automatically. Tell the user and do not repeat it on your own.",
                   attempts, fault=last_transient.kind)

    try:
        validated = tool.result.model_validate(raw)
    except ValidationError as e:
        return rec("invalid_output",
                   f"ERROR: {name} returned an unexpected format ({_fmt_errors(e)}). The result cannot be used. "
                   f"Tell the user the tool output was invalid; do not guess the missing data.", attempts)
    text = json.dumps(validated.model_dump(mode="json"), ensure_ascii=False)
    if len(text) > limits.max_result_chars:
        # Limits are only checked BETWEEN model calls, so one huge result would overshoot the token and
        # $ budget before any check could fire (first run, m02: 77k tokens, $0.117). Refuse it loudly instead.
        return rec("result_too_large",
                   f"ERROR: {name} returned {len(text)} characters, more than the limit of {limits.max_result_chars}. "
                   f"The result was NOT shown. Narrow the request (a smaller limit, more filters) and call again, "
                   f"or tell the user the request is too broad.", attempts)
    return rec("ok", text, attempts)
