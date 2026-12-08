"""Runs ONE request through the unchanged Part 3 agent, in a worker thread (never on the event loop).

Over the API (hm4_plan D5): the toolbox has only the read tools plus `create_ticket_draft`, and the guard has NO
confirmation channel, so a ticket request comes back as a pending action and nothing is written. `remember` is not
offered (memory writes are off); memory is read-only here.
"""

from __future__ import annotations

import dataclasses
import threading
from typing import Callable

from src.agent.executor import Block
from src.agent.guard import CONFIRM, Guard
from src.agent.llm import ChatModel
from src.agent.runtime import build_session
from src.service.settings import Principal

API_TOOLS = ["search_corpus", "list_findings", "get_finding", "find_by_cve", "create_ticket_draft"]

Emit = Callable[[dict], None]


class LockedRetriever:
    """One retriever shared by all requests. The Part 2 retriever is read-only for ranking, but `Embedder.embed`
    mutates a shared dict and rewrites a 14 MB cache file for every NEW query (spike 2026-12-08: no corruption seen
    in one run, but the write is not atomic). One lock around `search` serialises that; a search takes milliseconds
    when the query is cached and about 0.35 s when it is new, and the model call (seconds) is outside the lock."""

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


def run_agent_sync(state, principal: Principal, model: ChatModel, question: str, emit: Emit | None = None) -> dict:
    """Blocking. Call it with `asyncio.to_thread`."""
    names = [n for n in API_TOOLS if n != "search_corpus" or state.retriever is not None]
    retriever = state.retriever
    with build_session(principal.team, store=state.store,
                       retriever_factory=(lambda: retriever) if retriever is not None else None,
                       names=names, guard=_EventGuard(emit), warm=False, user_id=principal.user,
                       memory=state.memory, limits=state.limits,
                       system_version=state.system_version, tools_version=state.tools_version) as session:
        if emit is not None:
            session.toolbox = _with_events(session.toolbox, emit)
        return session.ask(model, question)
