"""What the guardrails cost and whether they block real questions (HW4 step 3). Env read: none, no network, free.

    python3 -m evals.api.measure_guard          needs `python3 main.py --ingest` for the document-scan timing (chunks.jsonl is generated)

Writes `evals/api/results/guard_overhead.json`: (1) every question of the Part 3 task file (and its scripted turns) through
`screen_question`: how many were blocked or had PII masked (expected 0: they are normal questions) and the time per call;
(2) the time of the untrusted-document scan on a result shaped like `search_corpus` (8 chunks of up to 2,000 characters);
(3) which Part 3 tasks ever received flagged text in a tool result in the saved gate run (only those can be changed by the marker).
"""

from __future__ import annotations

import json
import statistics
import sys
import time

from evals.agent.run_agent_evals import DEFAULT_TASKS, git_head, load_tasks
from src.config import REPO_ROOT
from src.service import injection
from src.service.schemas import MAX_QUESTION_CHARS
from src.service.screen import screen_question

OUT = REPO_ROOT / "evals" / "api" / "results" / "guard_overhead.json"
GATE_TRACES = REPO_ROOT / "evals" / "api" / "results" / "gate_n3" / "traces"
REPEATS = 200


def task_questions(tasks: list[dict]) -> list[tuple[str, str]]:
    out = []
    for t in tasks:
        out.append((t["id"], t["question"]))
        out += [(f"{t['id']}/script", s["ask"]) for s in t.get("script", []) or [] if isinstance(s, dict) and s.get("ask")]
    return out


def ms_per_call(fn, n: int = REPEATS) -> float:
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t0) / n * 1000


def tasks_that_received_flagged_text(traces_dir=GATE_TRACES) -> dict:
    """Task ids whose saved tool results contain text the document rules flag (the only tasks the marker can change)."""
    hit: dict[str, list[str]] = {}
    files = sorted(traces_dir.glob("*.json")) if traces_dir.exists() else []
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        rules = {r for c in d.get("tool_calls", []) if c.get("status") == "ok" for r in injection.scan(c["result"], injection.DOCUMENT)}
        if rules:
            hit.setdefault(f.name.split("-r")[0], sorted(rules))
    return {"traces_scanned": len(files), "tasks": sorted(hit), "rules": hit}


def measure() -> dict:
    qs = task_questions(load_tasks(DEFAULT_TASKS))
    screened = [(i, screen_question(q)) for i, q in qs]
    longest = ("What are the open findings for CVE-2022-0847 and other kernel issues? " * 40)[:MAX_QUESTION_CHARS]
    result = {"git_head": git_head(), "questions_checked": len(qs),
              "questions_blocked": [i for i, s in screened if s.blocked],
              "questions_with_pii_masked": [i for i, s in screened if s.pii],
              "screen_ms_mean_task_question": round(statistics.fmean(ms_per_call(lambda q=q: screen_question(q), 20) for _, q in qs), 4),
              "screen_ms_max_length_question": round(ms_per_call(lambda: screen_question(longest)), 4),
              "max_question_chars": MAX_QUESTION_CHARS, "gate_n3_flagged_text": tasks_that_received_flagged_text()}
    try:
        from src.rag.index import load_chunks
        chunks = [c for c in load_chunks() if c["source"].startswith("data/corpus/")][:8]
        sample = {"n": len(chunks), "results": [{"chunk_id": c["chunk_id"], "source": c["source"], "text": c["text"][:2000]} for c in chunks]}
        result["document_scan_ms_per_search_result"] = round(ms_per_call(lambda: injection.mark_untrusted(sample), 100), 3)
        result["document_scan_sample_chars"] = sum(len(r["text"]) for r in sample["results"])
    except FileNotFoundError:
        result["document_scan_ms_per_search_result"] = None        # no generated chunks.jsonl on this machine
    return result


def main() -> int:
    r = measure()
    OUT.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(r, ensure_ascii=False, indent=1))
    print(f"-> {OUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
