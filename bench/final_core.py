"""Measure the six predeclared final HTTP requests on an isolated Compose stack.

Env: BENCH_SECURITY_API_KEY, BENCH_DEV_API_KEY, BENCH_DATA_API_KEY.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

from bench.report import lat
from bench.run_bench import RESULTS_DIR, TASKS_FILE, ask_stream, to_row
from evals.agent.run_agent_evals import git_head

QUESTION_IDS = ("d01", "k01", "m01", "a02", "f02", "c02")


def save_summary(path: Path, rows: list[dict]) -> None:
    known_costs = [row["usd"] for row in rows if row["usd"] is not None]
    warm = [row for row in rows if not row["first_request"]]
    streamed = [row for row in warm if row["text_deltas"]]
    payload = {
        "planned": len(QUESTION_IDS),
        "attempted": len(rows),
        "completed": sum(row["status"] == 200 and row["done_s"] is not None and not row["error"] for row in rows),
        "cache_hits": sum(row["cache"] == "hit" for row in rows),
        "recorded_usd": round(sum(known_costs), 6),
        "unknown_cost_attempts": len(rows) - len(known_costs),
        "usd_per_1000_attempted": 1000 * sum(known_costs) / len(rows) if rows and len(known_costs) == len(rows) else None,
        "warm_completion_s": lat([row["done_s"] for row in warm]),
        "warm_first_text_s_streamed": lat([row["first_text_s"] for row in streamed]),
        "cold_query_id": rows[0]["query_id"] if rows else None,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=8000, type=int)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--max-usd", required=True, type=float)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.tag):
        parser.error("tag must contain only letters, digits, hyphens, and underscores")
    if not 1 <= args.port <= 65535 or not 0 < args.max_usd < float("inf"):
        parser.error("provide a valid port and a positive finite budget")

    tasks = {task["id"]: task for task in json.loads(TASKS_FILE.read_text(encoding="utf-8"))}
    keys = {role: os.environ.get(f"BENCH_{role.upper()}_API_KEY") for role in ("security", "dev", "data")}
    if not all(keys.values()) or len(set(keys.values())) != len(keys):
        parser.error("provide a distinct benchmark API key for each of security, dev, and data")
    base_url = f"http://127.0.0.1:{args.port}"
    out = RESULTS_DIR / args.tag
    rows: list[dict] = []
    with httpx.Client(base_url=base_url, timeout=90, trust_env=False) as client:
        health = client.get("/health")
        health.raise_for_status()
        out.mkdir()
        meta = {"git_head": git_head(), "started_at": datetime.now(timezone.utc).isoformat(),
                "max_usd": args.max_usd, "question_ids": QUESTION_IDS, "health": health.json()}
        (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        try:
            with (out / "requests.jsonl").open("x", encoding="utf-8") as transcript:
                for index, task_id in enumerate(QUESTION_IDS):
                    task = tasks[task_id]
                    response = ask_stream(client, keys[task["caller"]], task["question"])
                    row = to_row("uncached", 1, index, task, response, first_request=index == 0)
                    row.update(caller=task["caller"], deltas=response["deltas"])
                    rows.append(row)
                    transcript.write(json.dumps(row, ensure_ascii=False) + "\n")
                    transcript.flush()
                    print(task_id, row["status"], f"cache={row['cache']}", f"usd={row['usd']}", flush=True)
                    if row["usd"] is None or sum(entry["usd"] for entry in rows) > args.max_usd:
                        raise SystemExit("Benchmark stopped after an unpriced attempt or budget overrun")
        finally:
            save_summary(out / "summary.json", rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
