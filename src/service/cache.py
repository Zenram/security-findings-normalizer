"""Answer cache in Redis (hm4_plan D6).

The key holds EVERYTHING the answer depends on (brief: "after a prompt change the cache must not serve old
answers"): the normalised question, the model, the system prompt version, the tools version, the caller's team,
a hash of the user's memory block (style rules and facts change the answer), the date (the system prompt carries
"today" and policies are date dependent) and a fingerprint of the data (findings snapshot, corpus manifests).

What is stored is decided by `cacheable()`: only a clean, finished, read-only answer. Errors, limit stops,
refusals, pending actions, anything a guard blocked, anything built from a document the injection screen flagged,
anything that touched a failed tool and anything a BACKUP model answered (Step 5) are never stored.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from src.service.schemas import AskResponse

KEY_PREFIX = "ans:"
KEY_PARTS = ("question", "model", "system_version", "tools_version", "team", "memory_hash", "data_fingerprint", "today")

_TRAILING = re.compile(r"[\s.?!…]+$")


def normalize_question(q: str) -> str:
    """Case, spacing and trailing ? . ! are ignored; inner punctuation stays (C++ is not C)."""
    q = unicodedata.normalize("NFKC", q).casefold()
    return _TRAILING.sub("", " ".join(q.split()))


def cache_key(**parts: str) -> str:
    missing = set(KEY_PARTS) - set(parts)
    extra = set(parts) - set(KEY_PARTS)
    if missing or extra:
        raise ValueError(f"cache key parts differ from KEY_PARTS: missing {sorted(missing)}, unexpected {sorted(extra)}")
    material = json.dumps({k: (normalize_question(v) if k == "question" else v) for k, v in parts.items()},
                          sort_keys=True, ensure_ascii=False)
    return KEY_PREFIX + hashlib.sha256(material.encode("utf-8")).hexdigest()


def memory_hash(block: str) -> str:
    return hashlib.sha256(block.encode("utf-8")).hexdigest()[:16]


def cacheable(trace: dict) -> bool:
    if trace["stop"] != "answered" or not trace["answer"] or trace["pending_action"]:
        return False
    if trace.get("guard_flags"):                   # an answer built from text flagged as an injection is not replayed
        return False
    if trace.get("fallback"):                      # a backup model's answer must not come back later as the normal one
        return False
    # No tool may have failed, been blocked or had a side effect: such an answer must not be replayed.
    return all(c["status"] == "ok" and not c.get("side_effect") for c in trace["tool_calls"])


def to_payload(resp: AskResponse) -> str:
    return resp.model_dump_json(include={"answer", "stop", "stop_detail", "model", "steps", "tools_used"})


def from_payload(raw: str | bytes) -> dict | None:
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) and d.get("answer") else None
    except (json.JSONDecodeError, TypeError):
        return None


async def get(redis, key: str) -> dict | None:
    """A cache failure is a miss, never an error for the caller."""
    try:
        raw = await redis.get(key)
    except Exception:
        return None
    return from_payload(raw) if raw else None


async def put(redis, key: str, resp: AskResponse, ttl: int) -> None:
    try:
        await redis.set(key, to_payload(resp), ex=ttl)
    except Exception:
        return None
