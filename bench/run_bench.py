"""Latency and cost benchmark of the running service (HW4 step 2). Saves raw per-request data; `bench/report.py` makes the tables.

Env read: BENCH_API_TOKEN (the API token to send; or --key). The service needs RATE_LIMIT_REQUESTS and DAILY_TOKEN_BUDGET raised for a run.

    docker compose up -d --build --wait        # same env as the run you want to measure (MODEL_PROFILE, limits)
    python3 -m bench.run_bench --tag gemini_1 --passes 3 --price-note "gemini-3.5-flash $1.50/$9.00 per 1M, checked <date>"

What it does (all requests are sequential, through POST /ask/stream, so the numbers are single-user latency):
  1. UNCACHED passes: before each pass the answer cache is cleared (once per pass, never inside a pass), then the 20
     distinct queries run once each. Pass 1's first request is reported separately (the cold start).
  2. MIX: the cache is cleared once, then every query is sent twice in shuffled order (40 requests, 50 % repeats by
     construction). Hits and misses happen naturally; nothing is cleared inside the mix.
Record the first SSE event, first stage, first visible text, final answer, and completion separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import httpx

from evals.agent.run_agent_evals import git_head
from src.config import REPO_ROOT

QUERIES_FILE = REPO_ROOT / "bench" / "queries.json"
TASKS_FILE = REPO_ROOT / "evals" / "agent" / "tasks.json"
RESULTS_DIR = REPO_ROOT / "bench" / "results"
FLUSH_LUA = "local n=0 for _,k in ipairs(redis.call('keys','ans:*')) do redis.call('del',k) n=n+1 end return n"
DEFAULT_FLUSH_CMD = f"docker compose exec -T redis redis-cli EVAL \"{FLUSH_LUA}\" 0"


def load_queries(limit: int | None = None) -> list[dict]:
    spec = json.loads(QUERIES_FILE.read_text(encoding="utf-8"))
    tasks = {t["id"]: t for t in json.loads(TASKS_FILE.read_text(encoding="utf-8"))}
    out = [{"id": i, "question": tasks[i]["question"]} for i in spec["ids"]]
    if len({q["question"] for q in out}) != len(out):
        raise SystemExit("the benchmark queries must all be different (the cache would answer the repeats)")
    return out[:limit] if limit else out


def shell_flush(cmd: str) -> Callable[[], int]:
    """Clear the ans:* cache keys with a shell command that prints how many it deleted (rate and budget keys stay)."""
    def flush() -> int:
        done = subprocess.run(shlex.split(cmd), cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            raise SystemExit(f"cache flush failed: {done.stderr.strip()[:300]}")
        try:
            return int(done.stdout.strip().split()[-1])
        except (ValueError, IndexError):
            raise SystemExit(f"cache flush printed no key count: {done.stdout.strip()[:200]!r}")
    return flush


def ask_stream(client: httpx.Client, key: str, question: str) -> dict:
    """One request through SSE; returns timings (seconds, client side) and the answer event."""
    t0 = time.perf_counter()
    rec: dict = {"status": None, "trace_id": None, "first_event_s": None, "first_stage_s": None,
                 "first_text_s": None, "text_deltas": 0, "deltas": [], "answer_s": None, "done_s": None,
                 "error": None, "response": None, "failure_usage": None}
    event = None
    try:
        with client.stream("POST", "/ask/stream", json={"question": question}, headers={"Authorization": f"Bearer {key}"}) as r:
            rec["status"] = r.status_code
            if r.status_code != 200:
                r.read()
                rec["error"] = {"status": r.status_code, "detail": r.text[:200], "retry_after": r.headers.get("Retry-After")}
                return rec
            for line in r.iter_lines():
                now = time.perf_counter() - t0
                if line.startswith("event:"):
                    event = line[6:].strip()
                    if rec["first_event_s"] is None:
                        rec["first_event_s"] = now
                    if event == "stage" and rec["first_stage_s"] is None:
                        rec["first_stage_s"] = now
                elif line.startswith("data:"):
                    data = json.loads(line[5:])
                    if event == "start":
                        rec["trace_id"] = data.get("trace_id")
                    elif event == "stage" and data.get("stage") == "usage":
                        rec["failure_usage"] = data
                    elif event == "answer_delta" and (data.get("text") or "").strip():
                        rec["text_deltas"] += 1
                        rec["deltas"].append({"seconds": now, "text": data["text"]})
                        if rec["first_text_s"] is None:
                            rec["first_text_s"] = now
                    elif event == "answer":
                        rec["answer_s"], rec["response"] = now, data
                        if rec["first_text_s"] is None and (data.get("answer") or "").strip():
                            rec["first_text_s"] = now
                    elif event == "error":
                        rec["error"] = data
                    elif event == "done":
                        rec["done_s"] = now
    except httpx.HTTPError as e:
        rec["error"] = {"status": None, "detail": f"{type(e).__name__}: {e}"[:200]}
    finally:
        rec["elapsed_s"] = time.perf_counter() - t0
    return rec


def to_row(phase: str, pass_no: int | None, idx: int, query: dict, rec: dict, first_request: bool) -> dict:
    resp = rec["response"] or rec["failure_usage"] or {}
    answer = resp.get("answer") or ""
    return {
        "phase": phase, "pass": pass_no, "idx": idx, "query_id": query["id"], "first_request": first_request,
        "status": rec["status"], "error": rec["error"],
        "trace_id": rec["trace_id"],
        "first_event_s": rec["first_event_s"], "first_stage_s": rec["first_stage_s"],
        "first_text_s": rec["first_text_s"], "text_deltas": rec["text_deltas"],
        "answer_s": rec["answer_s"], "done_s": rec["done_s"], "elapsed_s": rec["elapsed_s"],
        "cache": resp.get("cache"), "stop": resp.get("stop"), "model": resp.get("model"), "steps": resp.get("steps"),
        "tokens_in": resp.get("tokens_in"), "tokens_out": resp.get("tokens_out"), "usd": resp.get("usd"),
        "fallback": resp.get("fallback"),
        "server_seconds": resp.get("seconds"), "stages_ms": resp.get("stages_ms"),
        "tools": [t["name"] for t in resp.get("tools_used") or []],
        "tool_statuses": [t["status"] for t in resp.get("tools_used") or []],
        "answer_sha": hashlib.sha256(answer.encode()).hexdigest()[:16] if answer else None, "answer": answer or None,
    }


def mix_order(queries: list[dict], copies: int, seed: int) -> list[dict]:
    """Every query `copies` times in a seeded random order (copies=2 means 50 % repeats)."""
    order = [q for q in queries for _ in range(copies)]
    random.Random(seed).shuffle(order)
    return order


def run(client: httpx.Client, key: str, queries: list[dict], flush: Callable[[], int], *, passes: int, copies: int,
        seed: int, out_file: Path, max_usd: float, log: Callable[[str], None] = print) -> list[dict]:
    rows: list[dict] = []
    spent = 0.0
    n = 0

    def one(phase: str, pass_no: int | None, idx: int, q: dict) -> None:
        nonlocal spent, n
        rec = ask_stream(client, key, q["question"])
        row = to_row(phase, pass_no, idx, q, rec, first_request=(n == 0))
        n += 1
        rows.append(row)
        with out_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        spent += row["usd"] or 0.0
        log(f"  {phase}{'' if pass_no is None else pass_no} {idx + 1:>2} {q['id']:<4} status={row['status']} "
            f"cache={row['cache'] or '-':<4} stop={row['stop'] or '-':<14} "
            f"answer={row['answer_s'] if row['answer_s'] is None else round(row['answer_s'], 2)}s usd={row['usd']} "
            f"spent=${spent:.4f}")
        if row["status"] == 429:
            raise SystemExit("got 429: raise RATE_LIMIT_REQUESTS and DAILY_TOKEN_BUDGET on the service for a benchmark run")
        if spent > max_usd:
            raise SystemExit(f"STOPPED: spent ${spent:.4f} > --max-usd {max_usd} (partial results are saved)")

    for p in range(1, passes + 1):
        log(f"pass {p}: cache cleared ({flush()} keys), {len(queries)} distinct queries")
        for i, q in enumerate(queries):
            one("uncached", p, i, q)
    log(f"mix: cache cleared ({flush()} keys), {len(queries) * copies} requests, seed {seed}")
    for i, q in enumerate(mix_order(queries, copies, seed)):
        one("mix", None, i, q)
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Benchmark the running service (HW4 step 2)")
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", default=os.environ.get("BENCH_API_TOKEN"), help="API token (or env BENCH_API_TOKEN)")
    ap.add_argument("--tag", required=True, help="result folder name under bench/results/")
    ap.add_argument("--passes", type=int, default=3, help="uncached passes over the distinct queries")
    ap.add_argument("--copies", type=int, default=2, help="mix: times each query is sent (2 = 50 %% repeats)")
    ap.add_argument("--limit-queries", type=int, default=None, help="use only the first N queries (smoke runs)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--flush-cmd", default=DEFAULT_FLUSH_CMD, help="shell command that clears ans:* keys and prints the count")
    ap.add_argument("--max-usd", type=float, default=3.0, help="abort when the summed usd passes this")
    ap.add_argument("--price-note", default="", help="model prices with the date and source, copied into the report")
    ap.add_argument("--service-note", default="", help="service settings used (rate limit, budget, profile), copied into the report")
    ap.add_argument("--timeout", type=float, default=400.0, help="per request, seconds (Ollama needs minutes)")
    args = ap.parse_args(argv)
    if not args.key:
        raise SystemExit("set BENCH_API_TOKEN or give --key")
    if args.copies < 1 or args.passes < 1:
        raise SystemExit("--passes and --copies must be >= 1")

    queries = load_queries(args.limit_queries)
    out = RESULTS_DIR / args.tag
    if out.exists():
        raise SystemExit(f"{out.relative_to(REPO_ROOT)} exists: pick a new --tag (results are never overwritten)")
    out.mkdir(parents=True)
    with httpx.Client(base_url=args.url, timeout=args.timeout) as client:
        health = client.get("/health")
        if health.status_code != 200:
            raise SystemExit(f"/health says {health.status_code}: {health.text[:200]}")
        meta = {"tag": args.tag, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "url": args.url, "health": health.json(),
                "passes": args.passes, "copies": args.copies, "seed": args.seed, "n_queries": len(queries),
                "query_ids": [q["id"] for q in queries], "git_head": git_head(), "max_usd": args.max_usd,
                "price_note": args.price_note, "service_note": args.service_note,
                "workload": f"{len(queries)} distinct queries; mix = each sent {args.copies}x in shuffled order "
                            f"({round(100 * (1 - 1 / args.copies))} % repeats by construction)"}
        (out / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
        run(client, args.key, queries, shell_flush(args.flush_cmd), passes=args.passes, copies=args.copies,
            seed=args.seed, out_file=out / "requests.jsonl", max_usd=args.max_usd)
    print(f"written: {out.relative_to(REPO_ROOT)}/   next: python3 -m bench.report {args.tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
