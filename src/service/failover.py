"""Model failover for one request (HW4 Step 5). Env used here: none (the chain and the limits come from settings.py).

When the PROVIDER of the primary model fails (timeout, 5xx, 429 after the SDK's own retries), the request is run again FROM
SCRATCH on the next tier: gemini-3.5-flash -> gemini-3.5-flash-lite -> Ollama. If every tier fails the caller gets the
usual 503 + Retry-After (never a 500). Why a restart and not a continuation: Gemini 3 tool calls carry a `thought_signature`
that only the model that wrote it understands, so the conversation of a failed Gemini attempt cannot be handed to another model.

What does NOT trigger a switch: auth, bad_request, cancelled (the client left), an empty reply. Those are not provider outages.
Every attempt has its own clock and limits (Ollama gets 300 s), tokens and cost of ALL attempts are charged to the caller,
the answer says which model produced it and why (`fallback` in the response), and a fallback answer is never cached.
"""

from __future__ import annotations

import logging
from typing import Callable

from src.agent.llm import ChatModel

log = logging.getLogger("service")
FALLBACK_KINDS = frozenset({"timeout", "unavailable", "rate_limit"})     # ModelCallError kinds that mean "the provider is down"


def failure_kind(trace: dict) -> str | None:
    """The provider failure kind of a finished attempt (one of FALLBACK_KINDS), or None when it did not fail that way."""
    if trace.get("stop") != "model_error":
        return None
    kind = (trace.get("stop_detail") or "").split(":", 1)[0].strip()
    return kind if kind in FALLBACK_KINDS else None


def notice_text(failed: list[dict], answered_by: str | None) -> str:
    """One sentence for the caller: what failed, and who answered instead."""
    what = ", ".join(f"{f['model']} ({f['reason']})" for f in failed)
    if answered_by is None:
        return f"Every model failed: {what}."
    return (f"Degraded mode: {what} failed. This answer comes from the backup model {answered_by}, which can be slower or "
            f"less accurate than the primary model. It is not cached.")


def _sum_usd(traces: list[dict]) -> float | None:
    values = [t["usd"] for t in traces]
    return None if any(v is None for v in values) else round(sum(values), 6)


def run_with_failover(state, principal, primary: ChatModel, fallbacks: list[tuple[ChatModel, object]], question: str,
                      emit: Callable[[dict], None] | None = None, *, runner: Callable) -> dict:
    """Blocking (worker thread). `fallbacks` = [(model, limits)] after the primary; `runner` = `run_agent_sync`.

    With no failure the trace is the runner's own, untouched. After a switch the final trace gets `fallback`
    ({failed: [{model, reason}], answered_by}) and the TOTALS of every attempt: tokens, usd, seconds, document flags.
    """
    chain: list[tuple[ChatModel, object]] = [(primary, None), *fallbacks]
    traces: list[dict] = []
    kind = None
    for i, (model, limits) in enumerate(chain):
        trace = runner(state, principal, model, question, emit, limits=limits) if limits is not None \
            else runner(state, principal, model, question, emit)
        traces.append(trace)
        kind = failure_kind(trace)
        if kind is None:
            break
        if i + 1 < len(chain):
            nxt = chain[i + 1][0].name
            log.info("failover: %s failed (%s), restarting the request on %s", trace["model"], kind, nxt)
            if emit:
                emit({"stage": "fallback", "from": trace["model"], "to": nxt, "reason": kind})
    final = traces[-1]
    if len(traces) == 1 and kind is None:
        return final
    exhausted = kind is not None                      # the last tier failed too
    failed = traces if exhausted else traces[:-1]
    final["fallback"] = {"failed": [{"model": t["model"], "reason": failure_kind(t) or "other"} for t in failed],
                         "answered_by": None if exhausted else final["model"]}
    final["failover_ms"] = round(sum(t["seconds"] for t in traces[:-1]) * 1000, 1)
    final["tokens_in"] = sum(t["tokens_in"] for t in traces)
    final["tokens_out"] = sum(t["tokens_out"] for t in traces)
    final["usd"] = _sum_usd(traces)
    final["usd_known"] = final["usd"] is not None
    final["seconds"] = round(sum(t["seconds"] for t in traces), 3)
    final["guard_flags"] = [f for t in traces for f in t.get("guard_flags", [])]
    return final
