"""Agent execution limits (HW3 step 1: "step limit, token/$ budget, timeouts").

The values below are STARTING values from the plan (hm3_plan AD6), overridable by
env. Final values are tuned from measured runs and recorded in REPORT_PART3.md —
they are not facts about what the right limits are.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import date

import src.config  # noqa: F401  (side effect: loads .env)


def today() -> str:
    """`TODAY` env freezes the date so date dependent behaviour is reproducible in evals."""
    return os.environ.get("TODAY") or date.today().isoformat()


def _env(name: str, default, cast):
    raw = os.environ.get(name)
    return cast(raw) if raw not in (None, "") else default


@dataclass(frozen=True)
class Limits:
    max_steps: int = 8              # model calls per request
    max_tool_calls: int = 10        # tool executions per request
    max_tokens: int = 40_000        # input + output tokens per request (summed over steps)
    max_usd: float = 0.05           # cost per request (enforced only if prices are known)
    max_seconds: float = 60.0       # wall clock for the whole request
    tool_timeout: float = 10.0      # one tool attempt
    max_repeats: int = 1            # same tool + same args executed more than this -> stop
    max_retries: int = 2            # extra attempts for RETRY-SAFE tools on transient errors
    backoff_base: float = 0.5       # seconds; attempt n waits backoff_base * 2**n
    max_result_chars: int = 20_000  # a tool result longer than this is NOT shown to the model (~5k tokens)
    max_empty_replies: int = 1      # an empty model reply is retried this many times, then model_error

    @classmethod
    def from_env(cls) -> "Limits":
        d = cls()
        return cls(
            max_steps=_env("AGENT_MAX_STEPS", d.max_steps, int),
            max_tool_calls=_env("AGENT_MAX_TOOL_CALLS", d.max_tool_calls, int),
            max_tokens=_env("AGENT_MAX_TOKENS", d.max_tokens, int),
            max_usd=_env("AGENT_MAX_USD", d.max_usd, float),
            max_seconds=_env("AGENT_MAX_SECONDS", d.max_seconds, float),
            tool_timeout=_env("AGENT_TOOL_TIMEOUT", d.tool_timeout, float),
            max_repeats=_env("AGENT_MAX_REPEATS", d.max_repeats, int),
            max_retries=_env("AGENT_MAX_RETRIES", d.max_retries, int),
            backoff_base=_env("AGENT_BACKOFF_BASE", d.backoff_base, float),
            max_result_chars=_env("AGENT_MAX_RESULT_CHARS", d.max_result_chars, int),
            max_empty_replies=_env("AGENT_MAX_EMPTY_REPLIES", d.max_empty_replies, int),
        )

    def as_dict(self) -> dict:
        return asdict(self)


# Stop reasons written to the trace. Exactly one per request.
STOP_ANSWERED = "answered"
STOP_MAX_STEPS = "max_steps"
STOP_MAX_TOOL_CALLS = "max_tool_calls"
STOP_BUDGET_TOKENS = "budget_tokens"
STOP_BUDGET_USD = "budget_usd"
STOP_TIMEOUT = "timeout"
STOP_REPEAT = "repeat"
STOP_MODEL_ERROR = "model_error"
STOP_AWAITING_CONFIRMATION = "awaiting_confirmation"
