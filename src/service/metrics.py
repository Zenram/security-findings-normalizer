"""In-process metrics for `GET /metrics` and the two alerts. Env used here: none (thresholds come from settings.py).

Four signals (Google SRE): latency (rolling p50/p95/p99), traffic (requests by endpoint and status, cache hit or miss),
errors (provider failures by kind incl. 429, backup-model answers, tool errors, guard blocks, the share of "I don't know" answers) and
saturation (rate-limit and budget refusals, jobs running, the caller's daily budget). Counters live in this process:
ONE uvicorn worker (see README), reset on restart.

Alerts (condition, who, what to do: README "Alerts"): `provider_errors_high` (counts PRIMARY failures, also the ones a backup model
rescued, so the alert does not go quiet when failover works) and `budget_near_limit`. Each logs ONE
ERROR line to the error log when it starts firing and one INFO line when it clears; `/metrics` shows the current state.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass

from src.agent.critic import ABSTAIN_PHRASES
from src.service.schemas import AskResponse

log = logging.getLogger("service")
LATENCY_KEEP = 1000                  # rolling window: the last N answers
PROVIDER_ALERT = "provider_errors_high"
BUDGET_ALERT = "budget_near_limit"
# Who is told and what to do (the same text as README.md, section "Alerts"; the error log line carries it so the reader needs no other file).
NOTIFY_AND_ACT = {
    PROVIDER_ALERT: "Notify: on-call engineer. Action: open the provider status page, then `grep -E 'model fallback|model provider failed' errors.log` "
                    "(rate_limit = quota or too many calls, unavailable/timeout = provider outage); answers come from a backup model "
                    "(slower or weaker, see `fallback` in the response) or, if every tier failed, clients get 503 + Retry-After",
    BUDGET_ALERT: "Notify: owner of the API key. Action: check in traces.jsonl whether the usage is expected (a loop?); raise "
                  "DAILY_TOKEN_BUDGET or stop the client; at 100% the key gets 429 until 00:00 UTC",
}


@dataclass(frozen=True)
class AlertConfig:
    error_rate: float = 0.2          # share of model-path requests that failed at the provider
    window_seconds: int = 300
    min_requests: int = 10           # fewer requests than this in the window: no verdict (one failure is not an outage)
    budget_fraction: float = 0.8     # share of the daily token budget of one key


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..100); None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * q // 100))          # ceil
    return ordered[int(rank) - 1]


def _latency(values: list[float]) -> dict:
    return {"n": len(values), **{f"p{q}": (round(percentile(values, q), 4) if values else None) for q in (50, 95, 99)}}


def is_abstention(answer: str | None) -> bool:
    """A phrase check, not a judgement: the answer says it cannot find or may not show something."""
    text = (answer or "").lower()
    return any(p in text for p in ABSTAIN_PHRASES)


class Metrics:
    def __init__(self, config: AlertConfig | None = None, clock=time.time):
        self.config, self.clock = config or AlertConfig(), clock
        self.started = clock()
        self._lock = threading.Lock()
        self._counts: Counter = Counter()
        self._answer_s: deque = deque(maxlen=LATENCY_KEEP)       # seconds of answers that called the model
        self._hit_s: deque = deque(maxlen=LATENCY_KEEP)          # seconds of cache hits
        self._http_s: deque = deque(maxlen=LATENCY_KEEP)         # seconds per HTTP request, all endpoints
        self._model_path: deque = deque()                        # (time, provider_failed) of requests that reached the model
        self._budget: dict[str, float] = {}                      # key_id -> share of the daily budget used (last seen)
        self._firing: dict[str, str] = {}                        # alert name (or name:key) -> detail while firing
        self._jobs_running = 0

    # ------------------------------------------------------------------ recording

    def record_http(self, endpoint: str, status: int, seconds: float) -> None:
        with self._lock:
            self._counts["requests"] += 1
            self._counts[f"endpoint.{endpoint}"] += 1
            self._counts[f"status.{status}"] += 1
            self._http_s.append(seconds)
            if status >= 500:
                self._counts["http_5xx"] += 1

    def record_refusal(self, reason: str) -> None:
        """A request the gateway refused: reason is rate_limited | budget_exhausted | store_unavailable."""
        with self._lock:
            self._counts[f"refused.{reason}"] += 1

    def job_started(self) -> None:
        with self._lock:
            self._jobs_running += 1
            self._counts["jobs_started"] += 1

    def job_finished(self) -> None:
        with self._lock:
            self._jobs_running = max(0, self._jobs_running - 1)

    def record_answer(self, resp: AskResponse) -> None:
        """One finished /ask, /ask/stream or job request (also a 503 caused by the provider)."""
        called_model = resp.cache != "hit" and resp.model != "none"
        with self._lock:
            self._counts[f"stop.{resp.stop}"] += 1
            self._counts[f"cache.{resp.cache}"] += 1
            (self._hit_s if resp.cache == "hit" else self._answer_s).append(resp.seconds)
            if resp.stop == "answered":
                self._counts["answered"] += 1
                if is_abstention(resp.answer):
                    self._counts["abstained"] += 1
            fb = resp.fallback
            if fb is not None:                                    # the primary failed: every failed tier counts by kind
                for f in fb.failed:
                    self._counts[f"provider_error.{f.reason}"] += 1
                self._counts["primary_failures"] += 1
                if fb.answered_by:
                    self._counts[f"fallback_answer.{fb.answered_by}"] += 1
                else:
                    self._counts["fallback_exhausted"] += 1
            elif resp.stop == "model_error":
                self._counts[f"provider_error.{(resp.stop_detail or 'other').split(':')[0].strip() or 'other'}"] += 1
                self._counts["primary_failures"] += 1
            for t in resp.tools_used:
                if t.status not in ("ok", "needs_confirmation"):
                    self._counts[f"tool_error.{t.status}"] += 1
            if called_model:
                self._model_path.append((self.clock(), resp.stop == "model_error" or fb is not None))
        self.evaluate()

    def note_budget(self, key_id: str, used: int, limit: int) -> None:
        """After a request is charged: the share of this key's daily token budget that is used."""
        with self._lock:
            self._budget[key_id] = used / limit if limit else 0.0
        self.evaluate()

    # ------------------------------------------------------------------ alerts

    def _provider_state(self, now: float) -> tuple[bool, str]:
        cutoff = now - self.config.window_seconds
        while self._model_path and self._model_path[0][0] < cutoff:
            self._model_path.popleft()
        total = len(self._model_path)
        failed = sum(1 for _, bad in self._model_path if bad)
        if total < self.config.min_requests:
            return False, f"{failed} of {total} model requests had a primary model failure in the last {self.config.window_seconds} s (below the minimum of {self.config.min_requests})"
        rate = failed / total
        return rate >= self.config.error_rate, (
            f"{failed} of {total} model requests had a primary model failure ({rate:.0%}) in the last {self.config.window_seconds} s "
            f"(alert at {self.config.error_rate:.0%} with at least {self.config.min_requests} requests)")

    def evaluate(self) -> list[dict]:
        """Recompute the alerts; log a line only on a change (firing starts, firing stops). Returns the current states."""
        events: list[tuple[int, str]] = []
        with self._lock:
            now = self.clock()
            states = []
            on, detail = self._provider_state(now)
            states.append((PROVIDER_ALERT, on, detail))
            for key_id, share in self._budget.items():
                states.append((f"{BUDGET_ALERT}:{key_id}", share >= self.config.budget_fraction,
                               f"API key {key_id} has used {share:.0%} of its daily token budget "
                               f"(alert at {self.config.budget_fraction:.0%})"))
            for name, firing, detail in states:
                was = name in self._firing
                if firing and not was:
                    self._firing[name] = detail
                    events.append((logging.ERROR, f"ALERT {name} FIRING: {detail}. {NOTIFY_AND_ACT[name.split(':')[0]]}"))
                elif not firing and was:
                    del self._firing[name]
                    events.append((logging.INFO, f"ALERT {name} resolved: {detail}"))
                elif firing:
                    self._firing[name] = detail
            current = [{"name": n, "firing": f, "detail": d} for n, f, d in states]
        for level, text in events:
            log.log(level, text)
        return current

    # ------------------------------------------------------------------ reading

    def _group(self, prefix: str) -> dict[str, int]:
        return {k[len(prefix):]: v for k, v in self._counts.items() if k.startswith(prefix)}

    def snapshot(self, *, guard: dict[str, int] | None = None, budget: dict | None = None) -> dict:
        alerts = self.evaluate()
        with self._lock:
            answered = self._counts["answered"]
            guard = guard or {}
            return {
                "uptime_seconds": round(self.clock() - self.started, 1),
                "latency": {
                    "answer_seconds": _latency(list(self._answer_s)),        # requests that called the model
                    "cache_hit_seconds": _latency(list(self._hit_s)),
                    "http_seconds": _latency(list(self._http_s)),            # every request, every endpoint
                },
                "traffic": {
                    "requests": self._counts["requests"],
                    "by_endpoint": self._group("endpoint."),
                    "by_status": self._group("status."),
                    "cache": self._group("cache."),
                    "stop": self._group("stop."),
                },
                "errors": {
                    "provider": self._group("provider_error."),                # by kind: rate_limit (429), unavailable (5xx), timeout, ...
                    "fallback": {"primary_failures": self._counts["primary_failures"],   # requests whose primary model failed
                                 "answered_by": self._group("fallback_answer."),         # backup model -> answers it gave
                                 "exhausted": self._counts["fallback_exhausted"]},       # every tier failed (a 503)
                    "tools": self._group("tool_error."),
                    "http_5xx": self._counts["http_5xx"],
                    "guard_input_blocked": guard.get("input_blocked", 0),
                    "guard_document_flagged": guard.get("document_flagged", 0),
                    "abstained": self._counts["abstained"],
                    "abstained_share": round(self._counts["abstained"] / answered, 4) if answered else None,
                },
                "saturation": {
                    "rate_limited": self._counts["refused.rate_limited"],
                    "budget_exhausted": self._counts["refused.budget_exhausted"],
                    "store_unavailable": self._counts["refused.store_unavailable"],
                    "jobs_running": self._jobs_running,
                    "budget": budget,                                          # the caller's key only (see app.py)
                },
                "guard": guard,
                "alerts": alerts,
            }


def endpoint_label(path: str) -> str:
    """The path without ids, so /jobs/<32 hex> is one label."""
    return "/jobs/{id}" if path.startswith("/jobs/") else path


class MetricsMiddleware:
    """Pure ASGI (no BaseHTTPMiddleware: it breaks streaming and background tasks): counts every HTTP request by status and time."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        metrics = getattr(getattr(scope.get("app"), "state", None), "metrics", None) if scope["type"] == "http" else None
        if metrics is None:
            await self.app(scope, receive, send)
            return
        status, t0 = 500, time.perf_counter()

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            metrics.record_http(endpoint_label(scope["path"]), status, time.perf_counter() - t0)
