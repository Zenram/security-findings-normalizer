"""Execution control (HW3 step 1): one pure function that says whether to stop and why.

Checked before every model call. A loop with a model inside has no natural end: on a
question with no answer it will search again and again. Each reason below is written to
the trace as the stop reason, and a non-answer stop returns a PARTIAL result, never a
silent timeout or an open-ended spend.
"""

from __future__ import annotations

import json
from collections import Counter

from src.agent.config import (
    STOP_BUDGET_TOKENS,
    STOP_BUDGET_USD,
    STOP_MAX_STEPS,
    STOP_MAX_TOOL_CALLS,
    STOP_REPEAT,
    STOP_TIMEOUT,
    Limits,
)


def call_signature(name: str, raw_args: str) -> str:
    """Same tool + same arguments, compared as parsed JSON (key order / spacing do not matter)."""
    try:
        return name + ":" + json.dumps(json.loads(raw_args or "{}"), sort_keys=True)
    except (json.JSONDecodeError, TypeError):
        return name + ":" + (raw_args or "")


def check_limits(trace: dict, limits: Limits, elapsed: float) -> tuple[str, str] | None:
    """(stop_reason, detail) or None to continue."""
    if len(trace["steps"]) >= limits.max_steps:
        return STOP_MAX_STEPS, f"{len(trace['steps'])} model calls (limit {limits.max_steps})"
    if len(trace["tool_calls"]) >= limits.max_tool_calls:
        return STOP_MAX_TOOL_CALLS, f"{len(trace['tool_calls'])} tool calls (limit {limits.max_tool_calls})"
    tokens = trace["tokens_in"] + trace["tokens_out"]
    if tokens >= limits.max_tokens:
        return STOP_BUDGET_TOKENS, f"{tokens} tokens (limit {limits.max_tokens})"
    if trace["usd"] is not None and trace["usd"] >= limits.max_usd:
        return STOP_BUDGET_USD, f"${trace['usd']:.4f} (limit ${limits.max_usd})"
    if elapsed >= limits.max_seconds:
        return STOP_TIMEOUT, f"{elapsed:.1f}s (limit {limits.max_seconds}s)"
    # The repeat rule catches a loop of identical READ calls. Side effects are bounded elsewhere: each distinct
    # action needs a person's approval, the ticket store is idempotent (a repeat returns the existing ticket),
    # and max_steps still applies. Counting them here made a duplicate request end the run with no answer
    # (post fix run, s04: the ticket was correct, the user got only a partial result).
    counts = Counter(call_signature(c["name"], c["args"]) for c in trace["tool_calls"]
                     if c["status"] != "skipped" and not c.get("side_effect"))
    for sig, n in counts.items():
        if n > limits.max_repeats:
            return STOP_REPEAT, f"{sig.split(':', 1)[0]} called {n} times with the same arguments"
    return None
