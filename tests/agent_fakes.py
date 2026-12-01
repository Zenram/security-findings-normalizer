"""Test doubles for the agent: a scripted model and a fake retriever. No keys, no network."""

from __future__ import annotations

import itertools
import json

from src.agent.llm import ChatModel, ModelCallError, Reply, ToolCall

_ids = itertools.count(1)


def reply(content: str | None = None, calls: list[tuple[str, dict | str]] | None = None,
          tin: int = 100, tout: int = 20, extra: dict | None = None, finish: str | None = "stop") -> Reply:
    """A model reply. `calls` = [(tool_name, args_dict_or_raw_json_string), ...]."""
    tcs = [ToolCall(id=f"call_{next(_ids)}", name=n,
                    arguments=a if isinstance(a, str) else json.dumps(a), extra=extra)
           for n, a in (calls or [])]
    return Reply(content=content, tool_calls=tcs, tokens_in=tin, tokens_out=tout, latency=0.01,
                 finish_reason=finish)


class ScriptedModel(ChatModel):
    """Returns the scripted replies in order. An Exception in the script is raised.
    Records every `messages` list it was called with (deep-copied)."""

    def __init__(self, script: list, price_in_per_1k: float | None = None,
                 price_out_per_1k: float | None = None, name: str = "fake"):
        self.script = list(script)
        self.name = name
        self.price_in_per_1k, self.price_out_per_1k = price_in_per_1k, price_out_per_1k
        self.seen: list[list[dict]] = []

    def chat(self, messages, tools=None, timeout=None):
        import copy
        self.seen.append(copy.deepcopy(messages))
        if not self.script:
            raise AssertionError("ScriptedModel ran out of replies (the agent called the model too often)")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def model_error(kind: str = "unavailable") -> ModelCallError:
    return ModelCallError(kind, "scripted failure")


class FakeRetriever:
    """Stands in for the Part 2 hybrid retriever (which loads an ONNX model)."""

    def __init__(self, hits: list[dict] | None = None):
        self.hits = hits if hits is not None else [
            {"chunk_id": "data/corpus/standard/HIPAA.md#3", "source": "data/corpus/standard/HIPAA.md",
             "doc_type": "standard", "section": "Access control", "text": "Enforce least privilege for IAM roles."},
        ]
        self.queries: list[tuple] = []

    def search(self, query, k=5, doc_types=None, formats=None):
        self.queries.append((query, k, doc_types))
        return self.hits[:k]
