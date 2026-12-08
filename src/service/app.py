"""The FastAPI app (HW4 step 1: the API layer).

Resources are created ONCE in `lifespan` and shared by every request: settings, the async model client, the Redis
client, the read-only findings store, the (locked) retriever and the read-only memory store. Per request: one
`Session` (own toolbox, guard, limits), run in a worker thread because the Part 3 agent loop is synchronous and
must not run on the event loop.

Order of checks for /ask, /ask/stream and /jobs:  key (401) -> body (422) -> rate limit (429) -> daily budget (429)
-> cache -> agent -> usage is added to the budget -> the answer is cached if it is clean.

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
from src.service import jobs, ratelimit
from src.service.deps import get_model, get_principal
from src.service.models import BridgeChatModel, build_client
from src.service.ratelimit import StoreUnavailable
from src.service.runner import LockedRetriever, run_agent_sync
from src.service.schemas import (AskRequest, AskResponse, HealthResponse, JobCreated, JobStatus, ToolUse)
from src.service.settings import Principal, Settings, SettingsError

log = logging.getLogger("service")
RETRY_AFTER_PROVIDER = 30     # seconds: what a client should wait when the model provider is down


def default_redis_factory(url: str):
    """The production client. `decode_responses=True`: every helper (jobs, cache, limits) works with str. Tests use
    fakeredis built the same way, and a test pins this flag (the first compose run found the bug: bytes keys made
    every job a 404)."""
    return aioredis.from_url(url, decode_responses=True)


def _data_fingerprint(store: FindingsStore) -> str:
    """What the answers are built from: the findings snapshot and the corpus manifests. A change in any of them
    must not be answered from the cache."""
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
               model_client=None, retriever=None, memory: MemoryStore | None = None) -> FastAPI:
    """The keyword arguments are test seams: fakeredis, a fake/slow model client, a fake retriever, a tmp memory."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or Settings.from_env()
        st = app.state
        st.settings, st.limits = cfg, cfg.agent_limits()
        st.system_version, st.tools_version = DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION
        st.model_client = model_client or build_client(cfg)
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

    app = FastAPI(title="Security findings agent", version="0.1.0", lifespan=lifespan)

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

    # ------------------------------------------------------------------ shared steps

    async def admit(state, principal: Principal) -> None:
        """Rate limit, then daily budget. Raises 429 (with Retry-After) or 503 when Redis is unreachable."""
        cfg = state.settings
        try:
            d = await ratelimit.check_rate(state.redis, principal.key_id, cfg.rate_limit_requests,
                                           cfg.rate_limit_window_seconds)
            if not d.allowed:
                raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": str(d.retry_after)})
            d = await ratelimit.check_budget(state.redis, principal.key_id, cfg.daily_token_budget)
            if not d.allowed:
                raise HTTPException(429, "daily token budget for this API key is used up",
                                    headers={"Retry-After": str(d.retry_after)})
        except StoreUnavailable as e:
            log.error("rate limit store unavailable: %s", type(e.__cause__ or e).__name__)
            raise HTTPException(503, "the service cannot meter usage right now; retry later",
                                headers={"Retry-After": "10"}) from e

    async def key_for(state, principal: Principal, model: ChatModel, question: str) -> str:
        block = await asyncio.to_thread(state.memory.block, principal.user)
        return answer_cache.cache_key(
            question=question, model=model.name, system_version=state.system_version,
            tools_version=state.tools_version, team=principal.team,
            memory_hash=answer_cache.memory_hash(block), data_fingerprint=state.data_fingerprint, today=today())

    async def answer(state, principal: Principal, model: ChatModel, question: str, trace_id: str, *,
                     use_cache: bool = True, emit=None, cache_key: str | None = None) -> AskResponse:
        """Cache -> agent -> budget -> cache store. Raises 503 when the provider failed."""
        key = cache_key or (await key_for(state, principal, model, question) if use_cache else None)
        if key:
            t0 = time.perf_counter()
            hit = await answer_cache.get(state.redis, key)
            if hit:
                if emit:
                    emit({"stage": "cache", "status": "hit"})
                return AskResponse(trace_id=trace_id, cache="hit", tokens_in=0, tokens_out=0, usd=0.0,
                                   seconds=round(time.perf_counter() - t0, 4), partial=None, pending_action=None,
                                   **hit)
        if isinstance(model, BridgeChatModel) and emit:
            model.on_call = emit
        trace = await asyncio.to_thread(run_agent_sync, state, principal, model, question, emit)
        resp = _to_response(trace_id, trace)
        if trace["stop"] == "model_error":
            raise HTTPException(503, "the model provider is unavailable; retry later",
                                headers={"Retry-After": str(RETRY_AFTER_PROVIDER)})
        await _charge(state, principal, resp)
        if key and answer_cache.cacheable(trace):
            await answer_cache.put(state.redis, key, resp, state.settings.cache_ttl_seconds)
        return resp

    async def _charge(state, principal: Principal, resp: AskResponse) -> None:
        try:
            await ratelimit.add_usage(state.redis, principal.key_id, resp.tokens_in + resp.tokens_out)
        except StoreUnavailable:
            log.error("could not record token usage for key %s", principal.key_id)   # the answer is already paid for

    # ------------------------------------------------------------------ /ask

    @app.post("/ask", response_model=AskResponse)
    async def ask(body: AskRequest, request: Request, principal: Principal = Depends(get_principal),
                  model: ChatModel = Depends(get_model)):
        state = request.app.state
        await admit(state, principal)
        return await answer(state, principal, model, body.question, uuid.uuid4().hex)

    # ------------------------------------------------------------------ /ask/stream (SSE)

    @app.post("/ask/stream")
    async def ask_stream(body: AskRequest, request: Request, principal: Principal = Depends(get_principal),
                         model: ChatModel = Depends(get_model)):
        """Server-sent events: `start`, then `stage` events (cache, model, tool, guard) as they happen, then
        `answer` and `done`. TTFT definition (REPORT): time to the first event (`start`, sent immediately) is NOT
        time to the first answer token; the final answer arrives as one event after the agent finished.
        Checks that can fail (401, 422, 429, 503) happen BEFORE the stream starts, so they keep their real status."""
        state = request.app.state
        await admit(state, principal)
        trace_id = uuid.uuid4().hex
        key = await key_for(state, principal, model, body.question)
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

        async def events():
            yield _sse("start", {"trace_id": trace_id})
            task = asyncio.create_task(answer(state, principal, model, body.question, trace_id, emit=emit,
                                              cache_key=key))
            task.add_done_callback(lambda _t: emit({"stage": "__end__"}))
            finished = False
            try:
                while True:
                    ev = await queue.get()
                    if ev.get("stage") == "__end__":
                        break
                    yield _sse("stage", ev)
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
                if not finished:                          # client went away: stop paying for model calls
                    cancelled.set()
                    task.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ jobs

    @app.post("/jobs", status_code=202, response_model=JobCreated)
    async def create_job(body: AskRequest, request: Request, background: BackgroundTasks,
                         principal: Principal = Depends(get_principal), model: ChatModel = Depends(get_model)):
        state = request.app.state
        await admit(state, principal)
        try:
            job_id = await jobs.create(state.redis, principal.key_id)
        except StoreUnavailable as e:
            raise HTTPException(503, "the job store is unavailable; retry later", headers={"Retry-After": "10"}) from e
        background.add_task(_run_job, state, job_id, principal, model, body.question)
        return JobCreated(job_id=job_id, status=jobs.QUEUED, status_url=f"/jobs/{job_id}")

    async def _run_job(state, job_id: str, principal: Principal, model: ChatModel, question: str) -> None:
        try:
            await jobs.update(state.redis, job_id, status=jobs.RUNNING)
            resp = await answer(state, principal, model, question, job_id, use_cache=False)
            await jobs.update(state.redis, job_id, status=jobs.DONE, finished_at=f"{time.time():.3f}",
                              result=resp.model_dump_json())
        except HTTPException as e:
            await _fail_job(state, job_id, str(e.detail))
        except Exception as e:                                        # never leak internals into the job record
            log.exception("job %s crashed", job_id)
            await _fail_job(state, job_id, "internal error")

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

    return app


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _to_response(trace_id: str, trace: dict) -> AskResponse:
    return AskResponse(
        trace_id=trace_id, answer=trace["answer"], stop=trace["stop"], stop_detail=trace["stop_detail"],
        pending_action=trace["pending_action"], partial=trace["partial"], model=trace["model"],
        tokens_in=trace["tokens_in"], tokens_out=trace["tokens_out"], usd=trace["usd"], seconds=trace["seconds"],
        steps=len(trace["steps"]),
        tools_used=[ToolUse(name=c["name"], status=c["status"]) for c in trace["tool_calls"]],
    )
