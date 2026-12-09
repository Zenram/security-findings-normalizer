"""The gateway's input screen: mask PII, then check for injection. Env used here: none.

One call per request, before the cache and before the model: `screen_question(raw)` returns the MASKED question (the only
text the model, the cache key and the logs ever see), the PII counts, and the injection rules that matched. A match blocks
the request (no model call, nothing cached). `GuardStats` keeps in-process counters for the later metrics step.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from dataclasses import dataclass, field

from src.service import injection
from src.service.pii import mask_pii

BLOCKED_STOP = "blocked_input"


@dataclass(frozen=True)
class Screened:
    question: str                                  # masked
    pii: dict[str, int] = field(default_factory=dict)
    input_rules: tuple[str, ...] = ()
    ms: float = 0.0

    @property
    def blocked(self) -> bool:
        return bool(self.input_rules)


def screen_question(raw: str) -> Screened:
    """Mask first, then scan the masked text (a mask never hides an attack phrase)."""
    t0 = time.perf_counter()
    masked = mask_pii(raw)
    rules = tuple(injection.scan(masked.text, injection.INPUT))
    return Screened(masked.text, dict(masked.counts), rules, round((time.perf_counter() - t0) * 1000, 2))


class GuardStats:
    """Counters since start (in process, one worker): screened, input_blocked, pii.<KIND>, document_flagged."""

    def __init__(self) -> None:
        self._counts: Counter = Counter()
        self._lock = threading.Lock()

    def add(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._counts[name] += n

    def record_screen(self, s: Screened) -> None:
        self.add("screened")
        if s.blocked:
            self.add("input_blocked")
        for kind, n in s.pii.items():
            self.add(f"pii.{kind}", n)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)
