"""Model clients for the service.

Env used here: FAKE_MODEL_FAILURE, FALLBACK_CHAIN, FAKE_BACKUP_FAILURE (via settings), GEMINI_API_KEY, GEMINI_MODEL, GEMINI_INPUT_PRICE_PER_1K,
GEMINI_OUTPUT_PRICE_PER_1K, GEMINI_LITE_MODEL, GEMINI_LITE_INPUT_PRICE_PER_1K, GEMINI_LITE_OUTPUT_PRICE_PER_1K, OLLAMA_HOST, OLLAMA_MODEL.

The Part 3 agent loop is synchronous and stays unchanged (it produced the Part 3 numbers). Its model call goes
through `BridgeChatModel`, a plain sync `ChatModel` that hands each call to an ASYNC client living on the main
event loop (created once in `lifespan`). The loop therefore runs in a worker thread and never blocks the event
loop; the network wait of every model call happens on the loop, where thousands of waits are cheap.

    request (event loop) --to_thread--> agent loop (worker thread)
                                          | BridgeChatModel.chat()  --run_coroutine_threadsafe-->  async client (event loop)
                                          <------------------------ Reply -----------------------

Spike 2026-12-08: 8 concurrent requests with 2 model calls of 0.5 s took 1.01 s, not 8 s.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from dataclasses import dataclass
from typing import Callable

import src.config as cfg
from src.agent.config import Limits
from src.agent.llm import GEMINI_BASE_URL, ChatModel, ModelCallError, Reply, ToolCall, _float_env, _token_usage
from src.service.settings import (GEMINI_LITE_DEFAULT_MODEL, PROFILE_FAKE, PROFILE_GEMINI, PROFILE_OLLAMA, TIER_FAKE_BACKUP,
                                  TIER_GEMINI_LITE, TIER_OLLAMA, Settings, SettingsError)
from src.service.streaming import CitedParagraphs, advisory_context

DEFAULT_MAX_OUTPUT_TOKENS = 4096        # same cap and reason as src.agent.llm (hidden reasoning is spent from it)
BRIDGE_GRACE_SECONDS = 5.0              # extra time the bridge waits beyond the call's own timeout


class AsyncOpenAICompatClient:
    """Async OpenAI-compatible client (Gemini, Ollama); same request, error kinds and token accounting as src/agent/llm.py."""

    def __init__(self, model: str, base_url: str, api_key: str, *, name: str,
                 price_in_per_1k: float | None, price_out_per_1k: float | None, temperature: float = 0.0,
                 max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS, default_timeout: float = 60.0,
                 max_retries: int = 2, http_client=None):
        from openai import AsyncOpenAI

        self.model, self.name = model, name
        self.price_in_per_1k, self.price_out_per_1k = price_in_per_1k, price_out_per_1k
        self.temperature, self.max_output_tokens, self.default_timeout = temperature, max_output_tokens, default_timeout
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=default_timeout,
                                  max_retries=max_retries, http_client=http_client)   # http_client: tests only

    async def chat(self, messages: list[dict], tools: list[dict] | None, timeout: float | None) -> Reply:
        import openai

        kwargs = {"model": self.model, "messages": messages, "temperature": self.temperature,
                  "max_tokens": self.max_output_tokens}
        if tools:
            kwargs["tools"] = tools
        t0 = time.perf_counter()
        try:
            r = await self.client.with_options(timeout=timeout or self.default_timeout).chat.completions.create(**kwargs)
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
        return Reply(content=msg.content, tool_calls=calls, tokens_in=tin, tokens_out=tout,
                     latency=time.perf_counter() - t0, finish_reason=r.choices[0].finish_reason,
                     tokens_reasoning=hidden)

    async def stream_advisory(self, messages: list[dict], timeout: float | None, output: CitedParagraphs) -> Reply:
        """Generate the final advisory text without tools or reasoning deltas."""
        import httpx
        import openai

        deadline = timeout or self.default_timeout
        started = time.perf_counter()
        usage = None
        finish_reason = None
        received_end = False
        failure = None
        answer = None
        try:
            async with asyncio.timeout(deadline):
                stream = await self.client.with_options(timeout=deadline, max_retries=0).chat.completions.create(
                    model=self.model, messages=messages, temperature=self.temperature, max_tokens=self.max_output_tokens,
                    stream=True, stream_options={"include_usage": True},
                )
                async with stream:
                    async for chunk in stream:
                        if chunk.usage is not None:
                            usage = chunk.usage
                        for choice in chunk.choices:
                            finish_reason = choice.finish_reason or finish_reason
                            if getattr(choice.delta, "tool_calls", None):
                                failure = ModelCallError("invalid_stream", "unexpected tool call in the answer stream")
                            content = getattr(choice.delta, "content", None)
                            if content and failure is None:
                                try:
                                    output.feed(content)
                                except ValueError as exc:
                                    failure = ModelCallError("invalid_stream", str(exc))
                received_end = True
            if failure is None:
                if finish_reason != "stop":
                    failure = ModelCallError("invalid_stream", "the provider did not complete the answer")
                else:
                    try:
                        answer = output.finish()
                    except ValueError as exc:
                        failure = ModelCallError("invalid_stream", str(exc))
        except (TimeoutError, httpx.TimeoutException, openai.APITimeoutError):
            failure = ModelCallError("timeout", "the provider stream timed out")
        except openai.RateLimitError:
            failure = ModelCallError("rate_limit", "the provider rate-limited the stream")
        except (httpx.RequestError, openai.InternalServerError, openai.APIConnectionError):
            failure = ModelCallError("unavailable", "the provider stream closed")
        except openai.OpenAIError:
            failure = ModelCallError("other", "the provider could not stream the answer")

        tin, tout, hidden = _token_usage(usage)
        reply = Reply(content=answer, tokens_in=tin, tokens_out=tout, tokens_reasoning=hidden,
                      latency=time.perf_counter() - started, finish_reason=finish_reason,
                      usage_known=received_end and usage is not None and usage.total_tokens is not None)
        if failure is not None:
            if output.parts:
                failure = ModelCallError("stream_interrupted", "the text stream ended before completion")
            failure.reply = reply
            raise failure
        return reply

    async def aclose(self) -> None:
        await self.client.close()


class FakeAsyncClient:
    """Deterministic offline model (MODEL_PROFILE=fake) that proves wiring only; `delay` simulates the network wait."""

    name = "fake:service-smoke"
    text = "[fake model] The service is wired correctly; this is not a real answer."
    price_in_per_1k = 0.0
    price_out_per_1k = 0.0
    default_timeout = 60.0

    def __init__(self, delay: float = 0.0, fail: str = ""):
        self.delay = delay
        self.fail = fail                            # a ModelCallError kind: every call fails like a provider outage
        self.calls = 0
        self.threads: set[str] = set()

    async def chat(self, messages, tools, timeout) -> Reply:
        self.calls += 1
        self.threads.add(threading.current_thread().name)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ModelCallError(self.fail, "injected failure (FAKE_MODEL_FAILURE)")
        return Reply(content=self.text, tokens_in=10, tokens_out=10, latency=self.delay, finish_reason="stop")

    async def aclose(self) -> None:
        return None


class FakeBackupClient(FakeAsyncClient):
    """The fake profile's backup tier (FALLBACK_CHAIN=fake-backup): another name and text so a switch is visible."""

    name = "fake:backup"
    text = "[fake backup model] The fallback tier answered; this is not a real answer."


class BridgeChatModel(ChatModel):
    """The sync `ChatModel` the unchanged agent loop uses inside the worker thread. One per request."""

    def __init__(self, client, loop: asyncio.AbstractEventLoop, *, cancelled: threading.Event | None = None,
                 on_call: Callable[[dict], None] | None = None):
        self.client, self.loop = client, loop
        self.name = client.name
        self.price_in_per_1k, self.price_out_per_1k = client.price_in_per_1k, client.price_out_per_1k
        self.cancelled = cancelled or threading.Event()
        self.on_call = on_call                      # progress hook (SSE stage events); called in the worker thread

    def _request(self, messages, tools, timeout):
        return self.client.chat(messages, tools, timeout)

    def chat(self, messages, tools=None, timeout=None) -> Reply:
        if threading.current_thread() is threading.main_thread():
            raise RuntimeError("BridgeChatModel.chat must run in a worker thread, not on the event loop")
        if self.cancelled.is_set():                 # the client went away: stop spending money
            raise ModelCallError("cancelled", "the client disconnected")
        wait = (timeout or self.client.default_timeout) + BRIDGE_GRACE_SECONDS
        if self.on_call:
            self.on_call({"stage": "model", "status": "start"})
        t0 = time.perf_counter()
        try:
            fut = asyncio.run_coroutine_threadsafe(self._request(messages, tools, timeout), self.loop)
        except RuntimeError as e:                   # the loop is closed: the service is shutting down
            raise ModelCallError("unavailable", "the service is shutting down") from e
        try:
            reply = fut.result(timeout=wait)
        except concurrent.futures.TimeoutError as e:
            fut.cancel()
            raise ModelCallError("timeout", f"no reply within {wait:.0f} s") from e
        except concurrent.futures.CancelledError as e:
            raise ModelCallError("unavailable", "the call was cancelled (shutdown)") from e
        if self.on_call:
            self.on_call({"stage": "model", "status": "end", "ms": round((time.perf_counter() - t0) * 1000),
                          "tool_calls": len(reply.tool_calls)})
        return reply


class AdvisoryStreamingModel(BridgeChatModel):
    """Use the provider stream after the normal agent retrieved the requested public advisory."""

    def __init__(self, client, loop, *, cve_id: str, cancelled, emit):
        super().__init__(client, loop, cancelled=cancelled, on_call=emit)
        self.source = f"data/corpus/cve/{cve_id.upper()}.md"
        self.emit = emit

    def _request(self, messages, tools, timeout):
        context = advisory_context(messages, self.source)
        if context is None:
            return super()._request(messages, tools, timeout)
        prompt, allowed_ids = context

        def publish(text: str) -> None:
            if not self.cancelled.is_set():
                self.emit({"text": text})

        return self.client.stream_advisory(prompt, timeout, CitedParagraphs(allowed_ids, publish))


@dataclass(frozen=True)
class Tier:
    """One fallback tier: its async client and ITS OWN execution limits (own wall clock; see Settings.limits_for)."""
    name: str
    client: object
    limits: Limits


def build_fallbacks(settings: Settings) -> list[Tier]:
    """The fallback tiers of the configured chain, in order; clients are created once in `lifespan`."""
    import os
    tiers: list[Tier] = []
    for name in settings.chain:
        if name == TIER_GEMINI_LITE:
            key = os.environ.get("GEMINI_API_KEY") or cfg.GEMINI_API_KEY
            if not key:
                raise SettingsError("FALLBACK_CHAIN=gemini-lite needs GEMINI_API_KEY (put it in .env or the environment)")
            model = os.environ.get("GEMINI_LITE_MODEL") or GEMINI_LITE_DEFAULT_MODEL
            client = AsyncOpenAICompatClient(
                model, GEMINI_BASE_URL, key, name=f"gemini:{model}",
                price_in_per_1k=_float_env("GEMINI_LITE_INPUT_PRICE_PER_1K"),
                price_out_per_1k=_float_env("GEMINI_LITE_OUTPUT_PRICE_PER_1K"))
        elif name == TIER_OLLAMA:
            client = AsyncOpenAICompatClient(
                cfg.OLLAMA_MODEL, cfg.OLLAMA_HOST.rstrip("/") + "/v1", "ollama", name=f"ollama:{cfg.OLLAMA_MODEL}",
                price_in_per_1k=0.0, price_out_per_1k=0.0, default_timeout=300.0)
        elif name == TIER_FAKE_BACKUP:
            client = FakeBackupClient(fail=settings.fake_backup_failure)
        else:
            raise SettingsError(f"unknown fallback tier {name!r}")
        tiers.append(Tier(name=name, client=client, limits=settings.limits_for(name)))
    return tiers


def build_client(settings: Settings):
    """The shared async client for the configured profile; created once in `lifespan`."""
    if settings.model_profile == PROFILE_FAKE:
        return FakeAsyncClient(fail=settings.fake_model_failure)
    if settings.model_profile == PROFILE_GEMINI:
        import os
        key = os.environ.get("GEMINI_API_KEY") or cfg.GEMINI_API_KEY
        if not key:
            raise SettingsError("MODEL_PROFILE=gemini needs GEMINI_API_KEY (put it in .env or the environment)")
        return AsyncOpenAICompatClient(
            cfg.GEMINI_MODEL, GEMINI_BASE_URL, key, name=f"gemini:{cfg.GEMINI_MODEL}",
            price_in_per_1k=_float_env("GEMINI_INPUT_PRICE_PER_1K"),
            price_out_per_1k=_float_env("GEMINI_OUTPUT_PRICE_PER_1K"))
    if settings.model_profile == PROFILE_OLLAMA:
        return AsyncOpenAICompatClient(
            cfg.OLLAMA_MODEL, cfg.OLLAMA_HOST.rstrip("/") + "/v1", "ollama", name=f"ollama:{cfg.OLLAMA_MODEL}",
            price_in_per_1k=0.0, price_out_per_1k=0.0, default_timeout=300.0)
    raise SettingsError(f"unknown model profile {settings.model_profile!r}")
