"""One JSON line per request (the trace file). Env used here: none (the folder is `LOG_DIR`, set in settings.py).

A line carries the shared `trace_id` (the same id as in the response, the SSE `start` event and the log lines), the stages
in the order a request passes them (guard, cache, setup, failover, retrieval, model, tools, other), per model call tokens and time,
per tool name, status and time, tokens and cost. EVERY text field goes through `pii.mask()` before it is written:
the question is already masked at the gateway, the answer and the tool results are not.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from src.service.pii import mask
from src.service.schemas import AskResponse

TRACE_NAME = "traces.jsonl"
STAGE_ORDER = ("guard", "cache", "setup", "failover", "retrieval", "model", "tools", "other")
ID_FIELDS = frozenset({"trace_id", "ts", "endpoint", "key_id", "model"})   # not free text: a mask could corrupt a hex id


def _mask_obj(obj, key: str = ""):
    """Mask every string in a nested value; id-like fields are left alone (a 32-hex id can contain a card-like digit run)."""
    if isinstance(obj, str):
        return obj if key in ID_FIELDS else mask(obj)
    if isinstance(obj, dict):
        return {k: _mask_obj(v, k) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_mask_obj(v, key) for v in obj]
    return obj


def trace_record(resp: AskResponse, *, endpoint: str, key_id: str, team: str, question: str, http_status: int = 200,
                 agent_trace: dict | None = None) -> dict:
    """The record for one request. `agent_trace` is the Part 3 trace (None for a cache hit, a block or a rejection)."""
    stages = resp.stages_ms or {}
    ordered = [{"name": n, "ms": stages[n]} for n in STAGE_ORDER if n in stages]
    ordered += [{"name": n, "ms": v} for n, v in stages.items() if n not in STAGE_ORDER]
    t = agent_trace or {}
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "trace_id": resp.trace_id, "endpoint": endpoint, "key_id": key_id, "team": team,
        "http_status": http_status, "stop": resp.stop, "stop_detail": resp.stop_detail, "cache": resp.cache,
        "model": resp.model, "question": question, "answer": resp.answer,
        "tokens_in": resp.tokens_in, "tokens_out": resp.tokens_out, "usd": resp.usd, "seconds": resp.seconds,
        "stages": ordered,
        "model_calls": [{"ms": round(s.get("latency", 0.0) * 1000, 1), "tokens_in": s.get("tokens_in", 0),
                         "tokens_out": s.get("tokens_out", 0)} for s in t.get("steps", [])],
        "tools": [{"name": c["name"], "status": c["status"], "ms": c.get("ms", 0)} for c in t.get("tool_calls", [])],
        "pii_masked": resp.pii_masked,
        "guard_flags": [f.model_dump() for f in resp.guard_flags],
        "fallback": resp.fallback.model_dump() if resp.fallback else None,
        "faults_fired": len(t.get("faults_fired", [])),
    }


def rejection_record(*, trace_id: str, endpoint: str, key_id: str, team: str, http_status: int, stop: str,
                     detail: str = "") -> dict:
    """A request refused before the agent ran (rate limit, budget, store down): no model, no tokens."""
    resp = AskResponse(trace_id=trace_id, answer=None, stop=stop, stop_detail=detail, model="none", tokens_in=0,
                       tokens_out=0, usd=0.0, seconds=0.0, steps=0, tools_used=[], stages_ms={})
    return trace_record(resp, endpoint=endpoint, key_id=key_id, team=team, question="", http_status=http_status)


class TraceWriter:
    """Appends masked JSON lines to `<LOG_DIR>/traces.jsonl`; with no folder it keeps nothing. A write error never fails a request."""

    def __init__(self, log_dir: str | Path | None):
        self.path: Path | None = None
        self._lock = threading.Lock()
        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            self.path = Path(log_dir) / TRACE_NAME

    def write(self, record: dict) -> bool:
        """Blocking (call it with `asyncio.to_thread`). Returns False when the line could not be written."""
        if self.path is None:
            return True
        line = json.dumps(_mask_obj(record), ensure_ascii=False)
        try:
            with self._lock, self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            return True
        except OSError:
            import logging
            logging.getLogger("service").error("could not write the trace file")
            return False
