"""The FastAPI app (HW4 step 1: the API layer).

Resources are created ONCE in `lifespan` and shared by every request: settings, the async model client, the Redis
client, the read-only findings store, the (locked) retriever and the read-only memory store. Per request: one
`Session` (own toolbox, guard, limits), run in a worker thread because the Part 3 agent loop is synchronous and
must not run on the event loop.

Order of checks for /ask, /ask/stream and /jobs:  key (401) -> body (422) -> rate limit (429) -> daily budget (429)
-> input screen (PII masked, injection blocked) -> cache -> agent (re-run on the next model tier if the provider fails,
failover.py) -> usage of every attempt is added to the budget -> the answer is cached if it is clean and came from the primary
model. Only the MASKED question reaches the cache key, the model and the logs.

Run:  uvicorn --factory src.service.app:create_app --host 0.0.0.0 --port 8000     (ONE worker: see README)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Callable

import redis.asyncio as aioredis
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from src.agent.config import today
from src.agent.llm import ChatModel
from src.agent.memory import MEMORY_DIR, MemoryStore
from src.agent.runtime import DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION
from src.config import REPO_ROOT
from src.mcp_server.store import FindingsStore
from src.service import cache as answer_cache
from src.service import failover, injection, jobs, logsetup, ratelimit
from src.service.deps import get_model, get_principal
from src.service.metrics import AlertConfig, Metrics, MetricsMiddleware
from src.service.models import AdvisoryStreamingModel, BridgeChatModel, Tier, build_client, build_fallbacks
from src.service.pii import install_log_masking
from src.service.ratelimit import StoreUnavailable
from src.service.runner import LockedRetriever, run_agent_sync, stage_timings
from src.service.schemas import (AskRequest, AskResponse, FailedAttempt, FallbackInfo, GuardFlag, HealthResponse, JobCreated,
                                 JobStatus, TokenIdentity, ToolUse)
from src.service.screen import BLOCKED_STOP, GuardStats, Screened, screen_question
from src.service.settings import PROFILE_GEMINI, Principal, Settings, SettingsError
from src.service.streaming import ADVISORY_QUESTION
from src.service.tokens import TokenStore
from src.service.trace import TraceWriter, rejection_record, trace_record

log = logging.getLogger("service")
RETRY_AFTER_PROVIDER = 30     # seconds: what a client should wait when the model provider is down


def default_redis_factory(url: str):
    """The production Redis client; decode_responses=True because every helper expects str (a test pins it)."""
    return aioredis.from_url(url, decode_responses=True)


def _data_fingerprint(store: FindingsStore) -> str:
    """Hash of what answers are built from (findings snapshot, corpus manifests); part of the cache key."""
    h = hashlib.sha256(store.snapshot_hash.encode())
    for rel in ("data/rag/ingest_manifest.json", "data/corpus_agent/manifest.json"):
        path = REPO_ROOT / rel
        h.update(path.read_bytes() if path.exists() else b"-")
    return h.hexdigest()[:16]


def _build_retriever(settings: Settings):
    from src.agent.tools import default_retriever_factory
    try:
        return LockedRetriever(default_retriever_factory())
    except FileNotFoundError as e:
        raise SettingsError(f"the retrieval index is missing ({e}); run `python3 main.py --ingest` "
                            f"or start with RETRIEVER=off") from e


def create_app(settings: Settings | None = None, *, redis_factory: Callable[[str], object] | None = None,
               model_client=None, retriever=None, memory: MemoryStore | None = None,
               fallback_tiers: list[Tier] | None = None, token_store: TokenStore | None = None) -> FastAPI:
    """The keyword arguments are test seams: fakeredis, a fake/slow model client (and backup tiers), a fake retriever, a tmp memory."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or Settings.from_env()
        install_log_masking()                                        # every log record of the process is masked
        st = app.state
        st.tokens = token_store if token_store is not None else TokenStore(cfg.token_dir)
        if token_store is None:
            st.tokens.prepare_bootstrap()
        st.guard_stats = GuardStats()
        st.metrics = Metrics(AlertConfig(cfg.alert_error_rate, cfg.alert_window_seconds, cfg.alert_min_requests,
                                         cfg.alert_budget_fraction))
        st.traces = TraceWriter(cfg.log_dir)
        error_log = logsetup.install_error_log(cfg.log_dir) if cfg.log_dir else None   # WARNING+ of the process -> errors.log
        st.settings, st.limits = cfg, cfg.agent_limits()
        st.system_version, st.tools_version = DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION
        st.model_client = model_client or build_client(cfg)
        st.fallbacks = fallback_tiers if fallback_tiers is not None else build_fallbacks(cfg)   # tiers after the primary
        st.store = FindingsStore()                                   # read-only snapshot, shared
        st.memory = memory if memory is not None else MemoryStore(MEMORY_DIR)   # read-only over the API
        st.data_fingerprint = _data_fingerprint(st.store)
        if retriever is not None:
            st.retriever = retriever
        elif cfg.use_retriever:
            st.retriever = await asyncio.to_thread(_build_retriever, cfg)    # loads an ONNX model: not on the loop
        else:
            st.retriever = None
        st.redis = (redis_factory or default_redis_factory)(cfg.redis_url)
        try:
            try:
                n = await jobs.mark_interrupted(st.redis)
                if n:
                    log.warning("marked %d job(s) as failed: interrupted by a restart", n)
            except Exception as e:                                   # Redis down at startup: /health will say so
                log.warning("could not scan for interrupted jobs: %s", type(e).__name__)
            yield
        finally:
            await st.redis.aclose()
            await st.model_client.aclose()
            for tier in st.fallbacks:
                await tier.client.aclose()
            logsetup.remove_error_log(error_log)

    app = FastAPI(title="Security findings agent", version="0.1.0", lifespan=lifespan)
    app.add_middleware(MetricsMiddleware)

    # ------------------------------------------------------------------ health

    @app.get("/health", response_model=HealthResponse)
    async def health(request: Request):
        try:
            await asyncio.wait_for(request.app.state.redis.ping(), timeout=1.0)
            redis_state = "ok"
        except Exception:                                             # any failure means "not reachable" here
            redis_state = "down"
        body = HealthResponse(status="ok" if redis_state == "ok" else "degraded", redis=redis_state,
                              model_profile=request.app.state.settings.model_profile)
        return JSONResponse(body.model_dump(), status_code=200 if redis_state == "ok" else 503)

    @app.get("/auth/me", response_model=TokenIdentity)
    def identity(principal: Principal = Depends(get_principal)):
        return TokenIdentity(token_id=principal.key_id, team=principal.team, user=principal.user, access=principal.access)

    # ------------------------------------------------------------------ shared steps

    async def refuse(state, principal: Principal, endpoint: str, status: int, reason: str) -> None:
        """A request the gateway turned away: count it, log it (errors.log) and leave a trace line."""
        state.metrics.record_refusal(reason)
        trace_id = uuid.uuid4().hex
        log.warning("request refused: trace=%s key=%s endpoint=%s status=%d reason=%s", trace_id, principal.key_id,
                    endpoint, status, reason)
        await asyncio.to_thread(state.traces.write, rejection_record(
            trace_id=trace_id, endpoint=endpoint, key_id=principal.key_id, team=principal.team, http_status=status,
            stop=reason))

    async def admit(state, principal: Principal, endpoint: str = "/ask") -> None:
        """Rate limit, then daily budget. Raises 429 (with Retry-After) or 503 when Redis is unreachable."""
        cfg = state.settings
        try:
            d = await ratelimit.check_rate(state.redis, principal.key_id, cfg.rate_limit_requests,
                                           cfg.rate_limit_window_seconds)
            if not d.allowed:
                await refuse(state, principal, endpoint, 429, "rate_limited")
                raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(d.retry_after)})
            d = await ratelimit.check_budget(state.redis, principal.key_id, cfg.daily_token_budget)
            if not d.allowed:
                await refuse(state, principal, endpoint, 429, "budget_exhausted")
                raise HTTPException(429, "daily token budget for this API key is used up",
                                    headers={"Retry-After": str(d.retry_after)})
        except StoreUnavailable as e:
            log.error("rate limit store unavailable: %s", type(e.__cause__ or e).__name__)
            await refuse(state, principal, endpoint, 503, "store_unavailable")
            raise HTTPException(503, "the service cannot meter usage right now; retry later",
                                headers={"Retry-After": "10"}) from e

    async def key_for(state, principal: Principal, model: ChatModel, question: str) -> str:
        block = await asyncio.to_thread(state.memory.block, principal.user)
        return answer_cache.cache_key(
            question=question, model=model.name, system_version=state.system_version,
            tools_version=state.tools_version, team=principal.team,
            memory_hash=answer_cache.memory_hash(block), data_fingerprint=state.data_fingerprint, today=today())

    def blocked_response(state, principal: Principal, scr: Screened, trace_id: str, emit) -> AskResponse:
        """The injection screen stopped the question: no model call, no cache, no tokens."""
        rules = list(scr.input_rules)
        log.warning("input blocked: trace=%s key=%s rules=%s", trace_id, principal.key_id, ",".join(rules))
        if emit:
            emit({"stage": "guard", "status": BLOCKED_STOP, "rules": rules})
        return AskResponse(
            trace_id=trace_id, answer=injection.REFUSAL.format(rules=", ".join(rules)), stop=BLOCKED_STOP,
            stop_detail=", ".join(rules), model="none", tokens_in=0, tokens_out=0, usd=0.0, seconds=scr.ms / 1000,
            steps=0, tools_used=[], stages_ms={"guard": scr.ms}, pii_masked=scr.pii,
            guard_flags=[GuardFlag(where="input", rules=rules)])

    async def observe(state, principal: Principal, endpoint: str, resp: AskResponse, scr: Screened,
                      agent_trace: dict | None = None, http_status: int = 200) -> None:
        """Metrics, error-log lines and one trace line for a finished request (the question in it is the masked one)."""
        state.metrics.record_answer(resp)
        if resp.stop == "model_error":
            log.error("model provider failed: trace=%s key=%s endpoint=%s detail=%s", resp.trace_id, principal.key_id,
                      endpoint, resp.stop_detail)
        if resp.fallback is not None and resp.fallback.answered_by:
            log.warning("model fallback: trace=%s key=%s endpoint=%s failed=[%s] answered_by=%s (backup model: slower or weaker, not cached)",
                        resp.trace_id, principal.key_id, endpoint,
                        ", ".join(f"{f.model} ({f.reason})" for f in resp.fallback.failed), resp.fallback.answered_by)
        for t in resp.tools_used:
            if t.status not in ("ok", "needs_confirmation"):
                log.warning("tool error: trace=%s key=%s tool=%s status=%s", resp.trace_id, principal.key_id, t.name,
                            t.status)
        await asyncio.to_thread(state.traces.write, trace_record(
            resp, endpoint=endpoint, key_id=principal.key_id, team=principal.team, question=scr.question,
            http_status=http_status, agent_trace=agent_trace))

    async def answer(state, principal: Principal, model: ChatModel, scr: Screened, trace_id: str, *,
                     use_cache: bool = True, emit=None, cache_key: str | None = None,
                     endpoint: str = "/ask") -> AskResponse:
        """Screen result -> cache -> agent -> budget -> cache store. Raises 503 when the provider failed."""
        state.guard_stats.record_screen(scr)
        if scr.pii:
            log.info("pii masked: trace=%s counts=%s", trace_id, scr.pii)
        if scr.blocked:
            resp = blocked_response(state, principal, scr, trace_id, emit)
            await observe(state, principal, endpoint, resp, scr)
            return resp
        question = scr.question
        t0 = time.perf_counter()
        key = cache_key or (await key_for(state, principal, model, question) if use_cache else None)
        if key:
            hit = await answer_cache.get(state.redis, key)
            if hit:
                if emit:
                    emit({"stage": "cache", "status": "hit"})
                took = time.perf_counter() - t0
                resp = AskResponse(trace_id=trace_id, cache="hit", tokens_in=0, tokens_out=0, usd=0.0,
                                   seconds=round(took, 4), partial=None, pending_action=None,
                                   stages_ms={"guard": scr.ms, "cache": round(took * 1000, 1)},
                                   pii_masked=scr.pii, **hit)
                await observe(state, principal, endpoint, resp, scr)
                return resp
        cache_ms = (time.perf_counter() - t0) * 1000
        if isinstance(model, BridgeChatModel) and emit:
            model.on_call = emit
        loop = asyncio.get_running_loop()
        backups = [(BridgeChatModel(t.client, loop, cancelled=getattr(model, "cancelled", None), on_call=emit), t.limits)
                   for t in state.fallbacks]
        trace = await asyncio.to_thread(failover.run_with_failover, state, principal, model, backups, question, emit,
                                        runner=run_agent_sync)
        resp = _to_response(trace_id, trace, cache_ms, scr)
        if resp.guard_flags:
            state.guard_stats.add("document_flagged", len(resp.guard_flags))
            log.warning("document flagged: trace=%s key=%s flags=%s", trace_id, principal.key_id,
                        [(f.tool, f.rules) for f in resp.guard_flags])
        if trace["stop"] == "model_error":
            if resp.tokens_in or resp.tokens_out:
                await _charge(state, principal, resp)
            await observe(state, principal, endpoint, resp, scr, trace, http_status=503)
            if emit and endpoint == "/ask/stream":
                emit({"stage": "usage", **resp.model_dump(include={"model", "tokens_in", "tokens_out", "usd", "fallback"})})
            raise HTTPException(503, "the model provider is unavailable; retry later",
                                headers={"Retry-After": str(RETRY_AFTER_PROVIDER)})
        await _charge(state, principal, resp)
        await observe(state, principal, endpoint, resp, scr, trace)
        disconnected = isinstance(model, AdvisoryStreamingModel) and model.cancelled.is_set()
        if key and not disconnected and answer_cache.cacheable(trace):
            await answer_cache.put(state.redis, key, resp, state.settings.cache_ttl_seconds)
        return resp

    async def _charge(state, principal: Principal, resp: AskResponse) -> None:
        try:
            total = await ratelimit.add_usage(state.redis, principal.key_id, resp.tokens_in + resp.tokens_out)
            state.metrics.note_budget(principal.key_id, total, state.settings.daily_token_budget)
        except StoreUnavailable:
            log.error("could not record token usage for key %s", principal.key_id)   # the answer is already paid for

    # ------------------------------------------------------------------ /ask

    @app.post("/ask", response_model=AskResponse)
    async def ask(body: AskRequest, request: Request, principal: Principal = Depends(get_principal),
                  model: ChatModel = Depends(get_model)):
        state = request.app.state
        await admit(state, principal, "/ask")
        return await answer(state, principal, model, screen_question(body.question), uuid.uuid4().hex)

    # ------------------------------------------------------------------ /ask/stream (SSE)

    @app.post("/ask/stream")
    async def ask_stream(body: AskRequest, request: Request, principal: Principal = Depends(get_principal),
                         model: ChatModel = Depends(get_model)):
        """SSE: start, stage events, answer, done; 401/422/429/503 keep their status because checks run before the stream."""
        state = request.app.state
        await admit(state, principal, "/ask/stream")
        trace_id = uuid.uuid4().hex
        scr = screen_question(body.question)
        key = None if scr.blocked else await key_for(state, principal, model, scr.question)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        cancelled = threading.Event()
        if isinstance(model, BridgeChatModel):
            model.cancelled = cancelled

        def emit(ev: dict) -> None:                       # called from the worker thread and from the loop
            try:
                loop.call_soon_threadsafe(queue.put_nowait, ev)
            except RuntimeError:                          # loop already closed (shutdown)
                pass

        match = ADVISORY_QUESTION.fullmatch(scr.question)
        if (not scr.blocked and match and state.settings.model_profile == PROFILE_GEMINI
                and isinstance(model, BridgeChatModel) and hasattr(model.client, "stream_advisory")):
            model = AdvisoryStreamingModel(model.client, loop, cve_id=match[1], cancelled=cancelled, emit=emit)

        def on_done(task: asyncio.Task) -> None:
            if not task.cancelled():
                task.exception()  # A disconnected client may never reach task.result().
            emit({"stage": "__end__"})

        async def events():
            yield _sse("start", {"trace_id": trace_id})
            task = asyncio.create_task(answer(state, principal, model, scr, trace_id, emit=emit, cache_key=key,
                                               endpoint="/ask/stream"))
            task.add_done_callback(on_done)
            finished = False
            try:
                while True:
                    ev = await queue.get()
                    if ev.get("stage") == "__end__":
                        break
                    if "stage" in ev:
                        yield _sse("stage", ev)
                    else:
                        yield _sse("answer_delta", ev)
                try:
                    resp = task.result()
                    yield _sse("answer", json.loads(resp.model_dump_json()))
                except HTTPException as e:
                    yield _sse("error", {"status": e.status_code, "detail": e.detail,
                                         "retry_after": (e.headers or {}).get("Retry-After")})
                except Exception as e:
                    log.exception("stream failed")
                    yield _sse("error", {"status": 500, "detail": "internal error"})
                yield _sse("done", {"trace_id": trace_id})
                finished = True
            finally:
                if not finished:
                    cancelled.set()
                    # An in-flight stream can finish within its deadline so reported usage is reconciled.
                    if not isinstance(model, AdvisoryStreamingModel):
                        task.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ jobs

    @app.post("/jobs", status_code=202, response_model=JobCreated)
    async def create_job(body: AskRequest, request: Request, background: BackgroundTasks,
                         principal: Principal = Depends(get_principal), model: ChatModel = Depends(get_model)):
        state = request.app.state
        await admit(state, principal, "/jobs")
        try:
            job_id = await jobs.create(state.redis, principal.key_id)
        except StoreUnavailable as e:
            raise HTTPException(503, "the job store is unavailable; retry later", headers={"Retry-After": "10"}) from e
        background.add_task(_run_job, state, job_id, principal, model, screen_question(body.question))
        return JobCreated(job_id=job_id, status=jobs.QUEUED, status_url=f"/jobs/{job_id}")

    async def _run_job(state, job_id: str, principal: Principal, model: ChatModel, scr: Screened) -> None:
        state.metrics.job_started()
        try:
            await jobs.update(state.redis, job_id, status=jobs.RUNNING)
            resp = await answer(state, principal, model, scr, job_id, use_cache=False, endpoint="/jobs")
            await jobs.update(state.redis, job_id, status=jobs.DONE, finished_at=f"{time.time():.3f}",
                              result=resp.model_dump_json())
        except HTTPException as e:
            await _fail_job(state, job_id, str(e.detail))
        except Exception as e:                                        # never leak internals into the job record
            log.exception("job %s crashed", job_id)
            await _fail_job(state, job_id, "internal error")
        finally:
            state.metrics.job_finished()

    async def _fail_job(state, job_id: str, message: str) -> None:
        try:
            await jobs.update(state.redis, job_id, status=jobs.FAILED, error=message,
                              finished_at=f"{time.time():.3f}")
        except StoreUnavailable:
            log.error("could not record the failure of job %s", job_id)

    @app.get("/jobs/{job_id}", response_model=JobStatus)
    async def job_status(job_id: str, request: Request, principal: Principal = Depends(get_principal)):
        try:
            data = await jobs.load(request.app.state.redis, job_id, principal.key_id)
        except StoreUnavailable as e:
            raise HTTPException(503, "the job store is unavailable; retry later", headers={"Retry-After": "10"}) from e
        if data is None:
            raise HTTPException(404, "job not found")
        result = AskResponse.model_validate_json(data["result"]) if data.get("result") else None
        return JobStatus(job_id=job_id, status=data["status"], created_at=float(data["created_at"]),
                         finished_at=float(data["finished_at"]) if data.get("finished_at") else None,
                         result=result, error=data.get("error"))

    # ------------------------------------------------------------------ metrics

    @app.get("/metrics")
    async def metrics(request: Request, principal: Principal = Depends(get_principal)):
        """Process-wide counters for Security. The budget belongs to the caller's token."""
        if principal.team != "security":
            raise HTTPException(403, "Security token required for service metrics")
        state = request.app.state
        limit = state.settings.daily_token_budget
        try:
            used = await ratelimit.used_today(state.redis, principal.key_id)
            budget = {"used_tokens": used, "limit_tokens": limit, "used_share": round(used / limit, 4)}
        except StoreUnavailable:
            budget = None                                              # Redis is down: say so instead of guessing
        return state.metrics.snapshot(guard=state.guard_stats.snapshot(), budget=budget)

    return app


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _to_response(trace_id: str, trace: dict, cache_ms: float = 0.0, scr: Screened | None = None) -> AskResponse:
    stages = stage_timings(trace, cache_ms)
    if scr is not None:
        stages = {"guard": scr.ms, **stages}
    return AskResponse(
        trace_id=trace_id, answer=trace["answer"], stop=trace["stop"], stop_detail=trace["stop_detail"],
        pending_action=trace["pending_action"], partial=trace["partial"], model=trace["model"],
        tokens_in=trace["tokens_in"], tokens_out=trace["tokens_out"], usd=trace["usd"], seconds=trace["seconds"],
        steps=len(trace["steps"]),
        tools_used=[ToolUse(name=c["name"], status=c["status"]) for c in trace["tool_calls"]],
        stages_ms=stages, pii_masked=dict(scr.pii) if scr is not None else {},
        guard_flags=[GuardFlag(**f) for f in trace.get("guard_flags", [])],
        fallback=_fallback_info(trace),
    )


def _fallback_info(trace: dict) -> FallbackInfo | None:
    fb = trace.get("fallback")
    if not fb:
        return None
    return FallbackInfo(notice=failover.notice_text(fb["failed"], fb["answered_by"]), answered_by=fb["answered_by"],
                        failed=[FailedAttempt(**f) for f in fb["failed"]])
