"""HW4 step 1: what the API hands to the agent (tool set, shared retriever lock)."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from src.agent.llm import ChatModel
from src.service.deps import get_model
from src.service.runner import API_TOOLS, LockedRetriever
from tests.agent_fakes import FakeRetriever, reply
from tests.service_helpers import KEY_SECURITY, make_client

H = {"X-API-Key": KEY_SECURITY}


class Recording(ChatModel):
    name = "recording"
    price_in_per_1k = price_out_per_1k = 0.0

    def __init__(self):
        self.offered: list[str] = []

    def chat(self, messages, tools=None, timeout=None):
        self.offered = [t["function"]["name"] for t in tools or []]
        return reply(content="ok")


def offered_tools(**seams) -> list[str]:
    model = Recording()
    with make_client(**seams) as c:
        c.app.dependency_overrides[get_model] = lambda: model
        assert c.post("/ask", json={"question": "hello"}, headers=H).status_code == 200
    return model.offered


def test_search_is_offered_only_when_a_retriever_exists_and_remember_never():
    with_retriever = offered_tools(retriever=FakeRetriever())
    without = offered_tools()
    assert set(with_retriever) == set(API_TOOLS)
    assert set(without) == set(API_TOOLS) - {"search_corpus"}
    assert "remember" not in with_retriever


def test_the_retriever_is_shared_and_search_is_serialised():
    """`Embedder.embed` rewrites a shared cache file for every new query; the lock keeps two searches from doing it
    at the same time. The lock must not leak: a second wave of searches still works."""
    state = {"now": 0, "max": 0}

    class Inner:
        chunks = [{"chunk_id": "c1"}]

        def search(self, query, k=5, doc_types=None, formats=None):
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            time.sleep(0.02)
            state["now"] -= 1
            return [query]

    locked = LockedRetriever(Inner())
    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(locked.search, [f"q{i}" for i in range(16)]))
    assert out == [[f"q{i}"] for i in range(16)]
    assert state["max"] == 1
    assert locked.chunks == [{"chunk_id": "c1"}]                       # `exact_cve_chunks` reads .chunks
    assert locked.search("again") == ["again"]


def test_memory_is_read_only_over_the_api(tmp_path):
    """The store is read for style rules (and part of the cache key) but nothing in a request writes it."""
    from src.agent.memory import MemoryStore
    memory = MemoryStore(tmp_path)
    memory.record_feedback("anna", "down", "answer in two sentences at most")
    before = sorted(p.name for p in tmp_path.iterdir())
    snapshot = {p.name: p.read_text() for p in tmp_path.iterdir()}
    with make_client(memory=memory) as c:
        for i in range(3):
            assert c.post("/ask", json={"question": f"question {i}"}, headers=H).status_code == 200
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == snapshot
