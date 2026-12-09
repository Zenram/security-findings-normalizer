"""The gateway's input screen: mask PII. Env used here: none.

One call per request, before the cache and before the model: `screen_question(raw)` returns the MASKED question (the only
text the model, the cache key and the logs ever see) and the PII counts. `GuardStats` keeps in-process counters for the later metrics step.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from dataclasses import dataclass, field

from src.service.pii import mask_pii


@dataclass(frozen=True)
class Screened:
    question: str                                  # masked
    pii: dict[str, int] = field(default_factory=dict)
    ms: float = 0.0


def screen_question(raw: str) -> Screened:
    """Mask the PII of the question."""
    t0 = time.perf_counter()
    masked = mask_pii(raw)
    return Screened(masked.text, dict(masked.counts), round((time.perf_counter() - t0) * 1000, 2))


class GuardStats:
    """Counters since start (in process, one worker): screened, pii.<KIND>."""

    def __init__(self) -> None:
        self._counts: Counter = Counter()
        self._lock = threading.Lock()

    def add(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._counts[name] += n

    def record_screen(self, s: Screened) -> None:
        self.add("screened")
        for kind, n in s.pii.items():
            self.add(f"pii.{kind}", n)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)
