"""`ChatModel`: multi-turn chat with tool calling (HW3 step 1, plan AD1).

Deliberately separate from Part 1/2's `ModelAdapter` (prompt-in/JSON-out): the
agent needs message history, `tool_calls`, tool-result turns and per-call usage,
and the Part 1/2 tests + CI gate depend on `ModelAdapter` staying as it is.

Gemini is reached through its OpenAI-compatible endpoint with the same
GEMINI_API_KEY as Parts 1-2. Ollama exposes the same /v1 API (optional profile).

Gemini 3 detail (found by the day-1 smoke test, see docs/AGENT_LOG.md): every tool
call carries `extra_content.google.thought_signature`, and the NEXT request must
send it back inside the assistant message or the API answers HTTP 400. We keep
`extra_content` verbatim on `ToolCall` and re-emit it in `assistant_message`.
"""

from __future__ import annotations

import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import src.config as cfg

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Gemini 3 "thinks" before it answers, and those hidden tokens are spent from this same cap. At 1024 the model
# sometimes used the whole cap thinking and returned an empty or cut off answer (finish_reason=length; first
# run s04, post fix run m02). Only the tokens actually used are billed, so a higher cap costs nothing by itself.
DEFAULT_MAX_OUTPUT_TOKENS = int(os.environ.get("AGENT_MAX_OUTPUT_TOKENS", "4096"))


class ModelCallError(Exception):
    """The model API failed (after the SDK's own retries). `kind` is one of
    timeout | rate_limit | unavailable | bad_request | auth | other."""

    def __init__(self, kind: str, message: str, reply: Reply | None = None):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.reply = reply


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str                     # JSON text exactly as the model wrote it (may be broken)
    extra: dict | None = None          # provider extras (Gemini thought_signature) — echo back


@dataclass
class Reply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0                # ALL output tokens, including hidden reasoning (what is billed)
    latency: float = 0.0
    finish_reason: str | None = None
    tokens_reasoning: int = 0          # the part of tokens_out the provider did not report as completion tokens
    usage_known: bool = True          # a terminated provider stream may omit usage


def assistant_message(reply: Reply) -> dict:
    """The model's reply in the format the API expects back in `messages`."""
    msg: dict = {"role": "assistant", "content": reply.content or ""}
    if reply.tool_calls:
        calls = []
        for c in reply.tool_calls:
            tc = {"id": c.id, "type": "function",
                  "function": {"name": c.name, "arguments": c.arguments}}
            if c.extra:
                tc["extra_content"] = c.extra
            calls.append(tc)
        msg["tool_calls"] = calls
    return msg


class ChatModel(ABC):
    name: str = "chat-model"
    price_in_per_1k: float | None = None     # USD per 1K input tokens; None = unknown
    price_out_per_1k: float | None = None

    @abstractmethod
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             timeout: float | None = None) -> Reply: ...

    def cost(self, tokens_in: int, tokens_out: int) -> float | None:
        """USD for one call, or None when the price is not configured. Never guessed."""
        if self.price_in_per_1k is None or self.price_out_per_1k is None:
            return None
        return tokens_in / 1000 * self.price_in_per_1k + tokens_out / 1000 * self.price_out_per_1k


def _float_env(name: str) -> float | None:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


class OpenAICompatChatModel(ChatModel):
    def __init__(self, model: str, base_url: str, api_key: str, *, name: str,
                 price_in_per_1k: float | None, price_out_per_1k: float | None,
                 temperature: float = 0.0, max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
                 default_timeout: float = 60.0, max_retries: int = 2):
        from openai import OpenAI  # imported lazily: tests with a fake model need no SDK

        self.model = model
        self.name = name
        self.price_in_per_1k, self.price_out_per_1k = price_in_per_1k, price_out_per_1k
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.default_timeout = default_timeout
        self.client = OpenAI(base_url=base_url, api_key=api_key,
                             timeout=default_timeout, max_retries=max_retries)

    def chat(self, messages, tools=None, timeout=None) -> Reply:
        import openai

        kwargs = {"model": self.model, "messages": messages, "temperature": self.temperature,
                  "max_tokens": self.max_output_tokens}
        if tools:
            kwargs["tools"] = tools
        t0 = time.perf_counter()
        try:
            r = self.client.with_options(timeout=timeout or self.default_timeout) \
                .chat.completions.create(**kwargs)
        except openai.APITimeoutError as e:
            raise ModelCallError("timeout", str(e)) from e
        except openai.RateLimitError as e:
            raise ModelCallError("rate_limit", str(e)) from e
        except openai.AuthenticationError as e:
            raise ModelCallError("auth", "authentication failed (check the API key)") from e
        except openai.BadRequestError as e:
            raise ModelCallError("bad_request", str(e)[:300]) from e
        except (openai.InternalServerError, openai.APIConnectionError) as e:
            raise ModelCallError("unavailable", str(e)[:300]) from e
        except openai.OpenAIError as e:
            raise ModelCallError("other", str(e)[:300]) from e

        msg = r.choices[0].message
        calls = []
        for c in msg.tool_calls or []:
            extra = getattr(c, "extra_content", None) or (c.model_extra or {}).get("extra_content")
            calls.append(ToolCall(c.id, c.function.name, c.function.arguments, extra))
        tin, tout, hidden = _token_usage(r.usage)
        return Reply(
            content=msg.content, tool_calls=calls, tokens_in=tin, tokens_out=tout,
            latency=time.perf_counter() - t0, finish_reason=r.choices[0].finish_reason,
            tokens_reasoning=hidden,
        )


def _token_usage(usage) -> tuple[int, int, int]:
    """(input, output, hidden) tokens. Gemini's compat layer reports `completion_tokens` WITHOUT its hidden
    reasoning tokens, but they are billed as output and they are spent from max_tokens. total - prompt is the
    real output; measured 2026-11-30: cap 1024 -> completion_tokens 124, total - prompt 1020. Providers that
    report no total fall back to completion_tokens (hidden = 0)."""
    if usage is None:
        return 0, 0, 0
    tin, completion = usage.prompt_tokens or 0, usage.completion_tokens or 0
    total = getattr(usage, "total_tokens", None) or 0
    real_out = max(completion, total - tin) if total else completion
    return tin, real_out, real_out - completion


def make_chat_model(which: str | None = None) -> ChatModel:
    """`gemini` (graded runs) or `ollama` (optional local profile)."""
    which = (which or os.environ.get("AGENT_MODEL") or "gemini").lower()
    if which == "gemini":
        key = os.environ.get("GEMINI_API_KEY") or cfg.GEMINI_API_KEY
        if not key:
            raise SystemExit("GEMINI_API_KEY is not set (put it in .env or the environment)")
        return OpenAICompatChatModel(
            cfg.GEMINI_MODEL, GEMINI_BASE_URL, key, name=f"gemini:{cfg.GEMINI_MODEL}",
            price_in_per_1k=_float_env("GEMINI_INPUT_PRICE_PER_1K"),
            price_out_per_1k=_float_env("GEMINI_OUTPUT_PRICE_PER_1K"),
        )
    if which == "ollama":
        return OpenAICompatChatModel(
            cfg.OLLAMA_MODEL, cfg.OLLAMA_HOST.rstrip("/") + "/v1", "ollama",
            name=f"ollama:{cfg.OLLAMA_MODEL}", price_in_per_1k=0.0, price_out_per_1k=0.0,
            default_timeout=120.0,
        )
    raise ValueError(f"unknown model {which!r}; expected gemini or ollama")
