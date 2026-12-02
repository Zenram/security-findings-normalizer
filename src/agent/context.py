"""Short-term memory: the conversation history that goes into one model request (HW3 step 3).

Order of one request:  system prompt (+ memory block)  ->  recent history  ->  the new question.
The history holds ONLY questions and final answers. Tool results live inside one turn and are not
carried over, so a long conversation does not drag old 5,000-character tool outputs along.

Two limits, both applied (the second is a simple cap reused from the author's earlier chatbot project, coffee_bot):
  * a token budget: whole user/assistant PAIRS, newest first, until the budget is used
  * at most MAX_HISTORY_MESSAGES messages
What is dropped is reported (`dropped`) and the model is told that older turns were left out.
"""

from __future__ import annotations

HISTORY_TOKEN_BUDGET = 1500
MAX_HISTORY_MESSAGES = 20


def estimate_tokens(text: str) -> int:
    """Rough count without a tokenizer: about 4 characters per token for English text."""
    return len(text) // 4 + 1


def build_history(history: list[dict], budget: int | None = HISTORY_TOKEN_BUDGET,
                  max_messages: int = MAX_HISTORY_MESSAGES) -> tuple[list[dict], int]:
    """Return (messages to send, number of older messages left out). `history` is a flat list of
    {"role": "user"|"assistant", "content": ...} in order, always ending on a complete pair."""
    pairs = [history[i:i + 2] for i in range(0, len(history) - len(history) % 2, 2)]
    kept: list[list[dict]] = []
    used = 0
    for pair in reversed(pairs):
        cost = sum(estimate_tokens(m["content"]) for m in pair)
        if len(kept) * 2 + 2 > max_messages or (budget is not None and used + cost > budget):
            break
        kept.append(pair)
        used += cost
    kept.reverse()
    messages = [m for pair in kept for m in pair]
    return messages, len(history) - len(messages)


def dropped_note(dropped: int) -> str:
    return f"{dropped} older message(s) of this conversation were left out to save space." if dropped else ""
