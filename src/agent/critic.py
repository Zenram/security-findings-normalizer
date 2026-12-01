"""Citation critic (HW3 step 3): a cheap code check on the final answer BEFORE the user sees it.

Two things it catches, both seen in practice with tool-using models:
  1. a citation no tool ever returned (an invented or mistyped id)
  2. an answer built on tool results that cites nothing

If it finds a problem, the loop sends ONE automatic correction request back to the model (counted as a
step, so the normal limits still apply). It does not judge whether the answer is true; that is what the
task checks are for. Deterministic, no extra model call.
"""

from __future__ import annotations

from src.agent.citations import cited_ids
from src.agent.loop import sources_seen

# An answer that says "the documents do not contain this" legitimately cites nothing.
ABSTAIN_PHRASES = (
    "not contain", "no information", "not find", "couldn't find", "could not find", "no relevant", "not covered",
    "not mentioned", "not in the", "does not cover", "cannot answer", "can't answer", "unable to", "unavailable",
    "access denied", "do not have access", "don't have access", "not allowed", "not visible", "hidden by policy",
    "не знайш", "не містить", "немає", "недоступн",
)


def _results(tool_calls: list[dict]) -> list[str]:
    return [c["result"] for c in tool_calls if c["status"] == "ok"]


def review(answer: str, tool_calls: list[dict]) -> str | None:
    """None if the answer is fine, otherwise the correction message for the model."""
    ids = cited_ids(answer)
    results = _results(tool_calls)
    # Facts come from the read tools. A ticket confirmation is not a claim that needs a source.
    sources = sources_seen([c for c in tool_calls if c["name"] != "create_ticket_draft"])
    invalid = [i for i in ids if not any(i in r for r in results)]
    if invalid:
        return (f"You cited {', '.join(invalid)}, but no tool returned that id. Cite only ids that appear in the "
                f"tool results above. Rewrite the answer and remove or replace the wrong citation(s).")
    # An answer that names the source it uses (even in backticks, or while asking the user for missing details) is
    # not "uncited": the rule is about answers that carry facts with no pointer to where they came from.
    names_a_source = any(src in (answer or "") for src in sources)
    if sources and not ids and not names_a_source and not any(p in (answer or "").lower() for p in ABSTAIN_PHRASES):
        return ("Your answer uses information from the tool results but cites no source. Rewrite it and put the "
                "chunk_id or finding_id of each fact in square brackets.")
    return None
