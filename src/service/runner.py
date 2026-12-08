"""Runs ONE request through the unchanged Part 3 agent, in a worker thread (never on the event loop).

Over the API (hm4_plan D5): the toolbox has only the read tools plus `create_ticket_draft`, and the guard has NO
confirmation channel, so a ticket request comes back as a pending action and nothing is written. `remember` is not
offered (memory writes are off); memory is read-only here.
"""

from __future__ import annotations

import threading

from src.agent.guard import CONFIRM, Guard
from src.agent.llm import ChatModel
from src.agent.runtime import build_session
from src.service.settings import Principal

API_TOOLS = ["search_corpus", "list_findings", "get_finding", "find_by_cve", "create_ticket_draft"]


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


def run_agent_sync(state, principal: Principal, model: ChatModel, question: str) -> dict:
    """Blocking. Call it with `asyncio.to_thread`."""
    names = [n for n in API_TOOLS if n != "search_corpus" or state.retriever is not None]
    retriever = state.retriever
    with build_session(principal.team, store=state.store,
                       retriever_factory=(lambda: retriever) if retriever is not None else None,
                       names=names, guard=Guard(CONFIRM, confirm=None), warm=False, user_id=principal.user,
                       memory=state.memory, limits=state.limits,
                       system_version=state.system_version, tools_version=state.tools_version) as session:
        return session.ask(model, question)
