"""Runs ONE request through the unchanged Part 3 agent, in a worker thread (never on the event loop).

Over the API (hm4_plan D5): the toolbox has only the read tools plus `create_ticket_draft`, and the guard has NO
confirmation channel, so a ticket request comes back as a pending action and nothing is written. `remember` is not
offered (memory writes are off); memory is read-only here.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from typing import Callable

from src.agent.executor import Block
from src.agent.faults import FaultInjector
from src.agent.guard import CONFIRM, Guard
from src.agent.llm import ChatModel
from src.agent.runtime import build_session
from src.service import injection
from src.service.settings import Principal

API_TOOLS = ["search_corpus", "list_findings", "get_finding", "find_by_cve", "create_ticket_draft"]

Emit = Callable[[dict], None]


class LockedRetriever:
    """One shared retriever; a lock serialises search because Part 2's embedder rewrites its cache file per new query."""

    def __init__(self, inner):
        self._inner = inner
        self._lock = threading.Lock()

    @property
    def chunks(self):
        return self._inner.chunks

    def search(self, *args, **kwargs):
        with self._lock:
            return self._inner.search(*args, **kwargs)


class _EventGuard(Guard):
    """The normal guard, plus a stage event when it stops an action."""

    def __init__(self, emit: Emit | None):
        super().__init__(CONFIRM, confirm=None)
        self._emit = emit

    def __call__(self, tool, args) -> Block | None:
        block = super().__call__(tool, args)
        if block is not None and self._emit:
            self._emit({"stage": "guard", "status": block.status, "tool": tool.name})
        return block


def _with_events(toolbox: dict, emit: Emit) -> dict:
    """Same tools, each announcing when it starts and ends. The tool logic itself is untouched."""
    wrapped = {}
    for name, tool in toolbox.items():
        def make(inner):
            def fn(args):
                emit({"stage": "tool", "name": inner.name, "status": "start"})
                try:
                    out = inner.fn(args)
                except Exception:
                    emit({"stage": "tool", "name": inner.name, "status": "error"})
                    raise
                emit({"stage": "tool", "name": inner.name, "status": "end"})
                return out
            return fn
        wrapped[name] = dataclasses.replace(tool, fn=make(tool))
    return wrapped


def _screen_documents(toolbox: dict, flags: list[dict], emit: Emit | None) -> dict:
    """Same tools; text a read tool returns is checked for instruction-like phrases and marked as untrusted data if it matches."""
    wrapped = {}
    for name, tool in toolbox.items():
        if tool.side_effect:                           # its result echoes the caller's own arguments, not a document
            wrapped[name] = tool
            continue

        def make(inner):
            def fn(args):
                result, rules = injection.mark_untrusted(inner.fn(args))
                if rules:
                    flags.append({"where": "document", "tool": inner.name, "rules": rules})
                    if emit:
                        emit({"stage": "guard", "status": "flagged", "tool": inner.name, "rules": rules})
                return result
            return fn
        wrapped[name] = dataclasses.replace(tool, fn=make(tool))
    return wrapped


def run_agent_sync(state, principal: Principal, model: ChatModel, question: str, emit: Emit | None = None, *,
                   faults=None, limits=None) -> dict:
    """Blocking. Call it with `asyncio.to_thread`. `faults` and `limits` are for the eval runner (per-task values)."""
    doc_flags: list[dict] = []
    spec = getattr(getattr(state, "settings", None), "faults", "")
    if faults is None and spec:
        faults = FaultInjector(spec)                   # a new injector per request: its "first N calls" counters are per request
    names = [n for n in API_TOOLS if n != "search_corpus" or state.retriever is not None]
    retriever = state.retriever
    t0 = time.perf_counter()
    with build_session(principal.team, store=state.store,
                       retriever_factory=(lambda: retriever) if retriever is not None else None,
                       names=names, guard=_EventGuard(emit), warm=False, user_id=principal.user,
                       memory=state.memory, limits=limits or state.limits, faults=faults,
                       system_version=state.system_version, tools_version=state.tools_version) as session:
        setup_ms = (time.perf_counter() - t0) * 1000
        session.toolbox = _screen_documents(session.toolbox, doc_flags, emit)
        if emit is not None:
            session.toolbox = _with_events(session.toolbox, emit)
        trace = session.ask(model, question)
    trace["service_setup_ms"] = round(setup_ms, 1)
    trace["guard_flags"] = doc_flags
    return trace


def stage_timings(trace: dict, cache_ms: float = 0.0) -> dict[str, float]:
    """Where one request's time went, in ms, from the agent trace (no new measurement, just a regrouping).

    cache = key + Redis lookup (a miss); setup = building the session; model = summed model-call latency;
    retrieval = `search_corpus` calls (the query embedding runs inside it); tools = the other tool calls;
    other = the rest of the agent loop (critic, guard, bridge hops between threads, JSON); failover = time spent on
    tiers that failed before the one that answered (only after a switch).
    """
    model_ms = sum(s.get("latency", 0.0) for s in trace["steps"]) * 1000
    retrieval_ms = sum(c.get("ms", 0) for c in trace["tool_calls"] if c["name"] == "search_corpus")
    tools_ms = sum(c.get("ms", 0) for c in trace["tool_calls"] if c["name"] != "search_corpus")
    failover_ms = trace.get("failover_ms", 0.0)          # time spent on tiers that failed before the one that answered
    other_ms = max(0.0, trace["seconds"] * 1000 - model_ms - retrieval_ms - tools_ms - failover_ms)
    stages = {"cache": round(cache_ms, 1), "setup": trace.get("service_setup_ms", 0.0), "model": round(model_ms, 1),
              "retrieval": round(retrieval_ms, 1), "tools": round(tools_ms, 1), "other": round(other_ms, 1)}
    if "failover_ms" in trace:
        stages["failover"] = failover_ms                  # only after a switch, so the usual stage set does not change
    return stages
