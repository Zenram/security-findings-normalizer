"""Before / after demo of user feedback (HW3 step 3), with the real model. PAID: about $0.10.

    python3 scripts/feedback_demo.py                 # prints the dialogue and writes evals/agent/results/feedback_demo.json

Two conversations with the same question, same persona, fresh memory each time:
  BEFORE  the user asks the question                                      -> answer A
  AFTER   the user rates an earlier answer with `/down <comment>`, then asks the same question -> answer B
The only difference is the style rule that the thumbs-down stored in memory. The README quotes the saved file.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent.config import Limits  # noqa: E402
from src.agent.guard import READ_ONLY, Guard  # noqa: E402
from src.agent.llm import make_chat_model  # noqa: E402
from src.agent.memory import MemoryStore  # noqa: E402
from src.agent.runtime import build_session  # noqa: E402
from src.agent.tools import default_retriever_factory  # noqa: E402
from src.config import REPO_ROOT  # noqa: E402

EARLIER_Q = "What does OWASP A03 recommend to prevent injection?"
COMMENT = "Too long. Answer in at most two short sentences."
QUESTION = "What does OWASP A01 Broken Access Control recommend to prevent it?"
OUT = REPO_ROOT / "evals" / "agent" / "results" / "feedback_demo.json"


def words(answer: str) -> int:
    return len(re.sub(r"\[[^\]]*\]", " ", answer).split())


def conversation(model, retriever, *, with_feedback: bool) -> dict:
    with tempfile.TemporaryDirectory(prefix="demo-memory-") as mem_dir:
        memory = MemoryStore(Path(mem_dir))
        session = build_session("security", memory=memory, user_id="demo", guard=Guard(READ_ONLY), warm=False,
                                retriever_factory=lambda: retriever, limits=Limits.from_env())
        turns = []
        if with_feedback:
            first = session.ask(model, EARLIER_Q)
            turns.append({"you": EARLIER_Q, "agent": first["answer"], "words": words(first["answer"]), "usd": first["usd"]})
            stored = session.feedback("down", COMMENT)
            turns.append({"you": f"/down {COMMENT}", "rule_stored": stored})
        t = session.ask(model, QUESTION)
        turns.append({"you": QUESTION, "agent": t["answer"], "words": words(t["answer"]), "usd": t["usd"]})
        return {"turns": turns, "rules_in_memory": memory.rules("demo"), "answer": t["answer"], "words": words(t["answer"])}


def main() -> int:
    os.environ["TODAY"] = "2026-12-01"
    model = make_chat_model(None)
    retriever = default_retriever_factory()
    before = conversation(model, retriever, with_feedback=False)
    after = conversation(model, retriever, with_feedback=True)
    result = {"model": model.name, "date": time.strftime("%Y-%m-%d"), "question": QUESTION, "comment": COMMENT,
              "before": before, "after": after,
              "usd_total": round(sum(x["usd"] or 0 for c in (before, after) for x in c["turns"] if "usd" in x), 4)}
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    for name, c in (("BEFORE (no feedback)", before), ("AFTER (/down stored a rule)", after)):
        print(f"\n=== {name} ===")
        for turn in c["turns"]:
            print(f"you>   {turn['you']}")
            if "agent" in turn:
                print(f"agent> {turn['agent']}\n       [{turn['words']} words]")
            else:
                print(f"       [rule stored: {turn['rule_stored']}]")
    print(f"\nwords: before {before['words']} -> after {after['words']} | written {OUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
