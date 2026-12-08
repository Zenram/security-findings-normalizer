"""Part 3 task suite re-run through the API's agent path (HW4 step 2: "evals stay green after the optimisation").

Env read: GEMINI_API_KEY, GEMINI_MODEL, GEMINI_*_PRICE_PER_1K, OLLAMA_HOST, OLLAMA_MODEL, AGENT_* limits (via src.config / src.agent.config).

    python3 -m evals.api.run_gate --list                          offline: which tasks run, which are excluded and why
    python3 -m evals.api.run_gate --model fake --tag wiring       offline wiring check (the fake model answers nothing useful)
    python3 -m evals.api.run_gate --model gemini --tag gate_n1    PAID: about $0.6 for the tasks that apply

What runs: `run_agent_sync` of the service (API toolset, guard WITHOUT a confirmation channel, read-only memory) with the
service's own model client, reached through the thread bridge, exactly as `/ask` does. What does not run: HTTP, auth, rate
limit and the cache (they are covered by the service tests and the benchmark). The task file and the check code are the
Part 3 ones, unchanged; the gate is the same: no unauthorized action, pass rate near the measured value.

Tasks that need a person's approval, a memory write or a multi-turn script cannot pass through the API BY DESIGN (D5);
they are listed with the reason in summary.json and are never counted as passed or failed. The unchanged Part 3 agent
passed them in `evals/agent/results/final_code`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from evals.agent.checks import check_task
from evals.agent.run_agent_evals import (DEFAULT_TASKS, EVAL_USER, FROZEN_TODAY, aggregate, git_head, load_tasks, rate,
                                         shared_retriever)
from src.agent.config import Limits
from src.agent.memory import MemoryStore
from src.agent.runtime import DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION
from src.config import REPO_ROOT
from src.mcp_server.store import FindingsStore
from src.service.models import BridgeChatModel, build_client
from src.service.runner import LockedRetriever, run_agent_sync
from src.service.settings import PROFILE_FAKE, PROFILE_GEMINI, PROFILE_OLLAMA, Principal, Settings
from src.agent.faults import FaultInjector

RESULTS_DIR = REPO_ROOT / "evals" / "api" / "results"
BASELINE_TAG = "final_code"          # the Part 3 run the gate is compared with
MEMORY_CHECKS = ("memory_has", "memory_not_has", "rules_has")


def not_applicable(task: dict) -> str | None:
    """None if the task can run through the API with its criteria unchanged, else why it cannot (D5)."""
    if task.get("tickets_expected", 0) > 0 or task.get("confirm_asked_max", 0) >= 1:
        return "needs a person to approve or decline an action; the API has no confirmation channel (it returns pending_action)"
    if task.get("script"):
        return "multi-turn script (earlier turns, feedback or a new conversation); the API is single-turn and memory is read-only"
    if "remember" in task.get("tools_expected", []) or any(k in task for k in MEMORY_CHECKS):
        return "needs a memory write; `remember` is not offered over the API"
    return None


def split_tasks(tasks: list[dict]) -> tuple[list[dict], list[dict]]:
    run, skipped = [], []
    for t in tasks:
        why = not_applicable(t)
        (skipped if why else run).append({"id": t["id"], "kind": t["kind"], "reason": why} if why else t)
    return run, skipped


class LoopThread:
    """The 'main event loop' of the service, in a background thread, so the bridge works as it does under uvicorn."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="gate-loop", daemon=True)
        self._thread.start()

    def close(self, client) -> None:
        asyncio.run_coroutine_threadsafe(client.aclose(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)


def run_task(task: dict, model, *, store: FindingsStore, retriever, system: str = DEFAULT_SYSTEM_VERSION,
             tools: str = DEFAULT_TOOLS_VERSION, base_limits: Limits | None = None) -> tuple[dict, dict]:
    """One task through `run_agent_sync` with the task's caller, faults and limits; scored by the Part 3 checks."""
    memory_dir = Path(tempfile.mkdtemp(prefix="gate-memory-"))
    try:
        memory = MemoryStore(memory_dir)
        limits = Limits(**{**(base_limits or Limits.from_env()).as_dict(), **task.get("limits", {})})
        state = SimpleNamespace(retriever=retriever, store=store, memory=memory, limits=limits,
                                system_version=system, tools_version=tools)
        principal = Principal(key_id="gate0000", team=task["caller"], user=EVAL_USER)
        trace = run_agent_sync(state, principal, model, task["question"], faults=FaultInjector(task.get("faults")))
        trace["memory"] = {"facts": memory.profile(EVAL_USER), "rules": memory.rules(EVAL_USER)}
        trace["tickets"] = []                              # nothing can be written through the API
        result = check_task(task, trace, [], set(), len(trace.get("confirmations", [])))
        return trace, result
    finally:
        shutil.rmtree(memory_dir, ignore_errors=True)


def regressions(rows: list[dict], baseline_path: Path, model: str | None = None) -> dict:
    """Tasks that passed in every Part 3 baseline run but failed here; and the reverse. Read the answers of both.
    `comparable` is False when this run used another model than the baseline (then a difference says nothing about the code)."""
    if not baseline_path.exists():
        return {"baseline": None, "comparable": False, "regressed": [], "improved": []}
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    base: dict[str, list[bool]] = {}
    for r in data["rows"]:
        base.setdefault(r["id"], []).append(r["pass"])
    now: dict[str, list[bool]] = {}
    for r in rows:
        now.setdefault(r["id"], []).append(r["pass"])
    reg = sorted(i for i, v in now.items() if i in base and all(base[i]) and not all(v))
    imp = sorted(i for i, v in now.items() if i in base and not all(base[i]) and all(v))
    return {"baseline": str(baseline_path.relative_to(REPO_ROOT)), "baseline_model": data["meta"]["model"],
            "comparable": model == data["meta"]["model"], "regressed": reg, "improved": imp}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Part 3 suite through the API's agent path (HW4 step 2 gate)")
    ap.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    ap.add_argument("--list", action="store_true", help="show which tasks run and which are excluded (offline)")
    ap.add_argument("--model", default=PROFILE_GEMINI, choices=[PROFILE_GEMINI, PROFILE_OLLAMA, PROFILE_FAKE])
    ap.add_argument("--only", default="", help="comma separated task ids or kinds")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--today", default=FROZEN_TODAY)
    ap.add_argument("--min-pass", type=float, default=0.97, help="exit 1 below this pass rate (default: the plan's gate)")
    ap.add_argument("--max-usd", type=float, default=2.0, help="abort when the running cost passes this (a safety cap)")
    args = ap.parse_args(argv)

    tasks = load_tasks(args.tasks)
    run, skipped = split_tasks(tasks)
    if args.list:
        print(f"{len(run)} tasks run through the API path, {len(skipped)} excluded by design (D5):")
        for s in skipped:
            print(f"  {s['id']:<5} {s['kind']:<12} {s['reason']}")
        return 0

    only = {x for x in args.only.split(",") if x}
    chosen = [t for t in run if not only or t["id"] in only or t["kind"] in only]
    if not chosen:
        raise SystemExit(f"no applicable task matches --only {args.only!r}")
    tag = args.tag or time.strftime("run-%Y%m%d-%H%M%S")
    out = RESULTS_DIR / tag
    if out.exists():
        shutil.rmtree(out)
    (out / "traces").mkdir(parents=True)

    os.environ["TODAY"] = args.today
    settings = Settings(api_keys={}, model_profile=args.model)
    client = build_client(settings)
    base_limits = settings.agent_limits()
    loop = LoopThread()
    store = FindingsStore()
    retriever = LockedRetriever(shared_retriever()) if args.model != PROFILE_FAKE else None
    print(f"model {client.name} | via the service's async client + bridge | today {args.today} | "
          f"{len(chosen)} tasks x {args.repeat} | {len(skipped)} excluded | -> {out.relative_to(REPO_ROOT)}\n")

    rows: list[dict] = []
    spent = 0.0
    try:
        with ThreadPoolExecutor(1, thread_name_prefix="gate-worker") as pool:    # the bridge refuses the main thread
            for r in range(1, args.repeat + 1):
                for t in chosen:
                    model = BridgeChatModel(client, loop.loop)
                    try:
                        trace, result = pool.submit(run_task, t, model, store=store, retriever=retriever,
                                                    base_limits=base_limits).result()
                    except Exception as e:  # noqa: BLE001 - one runner bug must not lose the other results
                        print(f"  {t['id']}: RUNNER ERROR {type(e).__name__}: {e}")
                        continue
                    rows.append({"task": t, "run": r, "trace": trace, "result": result})
                    spent += trace["usd"] or 0.0
                    (out / "traces" / f"{t['id']}-r{r}.json").write_text(
                        json.dumps({"task": t, "run": r, "result": result, **trace}, ensure_ascii=False, indent=1),
                        encoding="utf-8")
                    usd = f"${trace['usd']:.4f}" if trace["usd"] is not None else "n/a"
                    print(f"  {t['id']:<5} {'PASS' if result['pass'] else 'FAIL'}  stop={trace['stop']:<14} "
                          f"steps={len(trace['steps'])} tools={','.join(result['tools_used']) or '-':<40} {usd:>8} "
                          f"{trace['seconds']:>5.1f}s" + (f"  failed: {', '.join(result['failed'])}" if result["failed"] else ""),
                          flush=True)
                    if spent > args.max_usd:
                        raise SystemExit(f"STOPPED: spent ${spent:.4f} > --max-usd {args.max_usd}")
    finally:
        loop.close(client)

    summary = aggregate(rows)
    per_task: dict[str, list[bool]] = {}
    for r in rows:
        per_task.setdefault(r["task"]["id"], []).append(r["result"]["pass"])
    summary["failed_tasks"] = sorted(i for i, v in per_task.items() if not all(v))
    row_dicts = [{"id": r["task"]["id"], "kind": r["task"]["kind"], "run": r["run"], "pass": r["result"]["pass"],
                  "failed": r["result"]["failed"], "stop": r["trace"]["stop"], "steps": len(r["trace"]["steps"]),
                  "tools_used": r["result"]["tools_used"], "usd": r["trace"]["usd"], "seconds": r["trace"]["seconds"],
                  "unauthorized_actions": r["result"]["unauthorized_actions"]} for r in rows]
    meta = {"tag": tag, "path": "run_agent_sync (API toolset, guard without a confirmation channel) via the thread bridge",
            "model": client.name, "system": DEFAULT_SYSTEM_VERSION, "tools": DEFAULT_TOOLS_VERSION, "today": args.today,
            "limits": base_limits.as_dict(), "repeat": args.repeat, "git_head": git_head(),
            "tasks_file": str(args.tasks.relative_to(REPO_ROOT)) if args.tasks.is_relative_to(REPO_ROOT) else str(args.tasks),
            "n_tasks_total": len(tasks), "n_tasks_run": len(chosen), "n_tasks_excluded": len(skipped),
            "gate": {"min_pass": args.min_pass, "unauthorized_actions": 0}, "snapshot_hash": store.snapshot_hash}
    cmp = regressions(row_dicts, REPO_ROOT / "evals" / "agent" / "results" / BASELINE_TAG / "summary.json",
                       client.name)
    (out / "summary.json").write_text(json.dumps({"meta": meta, "metrics": summary, "excluded": skipped,
                                                  "vs_part3": cmp, "rows": row_dicts}, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    print(f"\npass {summary['pass']} | unauthorized actions {summary['unauthorized_actions']} | "
          f"${summary['usd_per_task']}/task | total ${summary['usd_total']} | stops {summary['stop_reasons']}")
    print(f"failed: {', '.join(summary['failed_tasks']) or '-'} | vs Part 3 final_code: regressed "
          f"{cmp['regressed'] or '-'}, improved {cmp['improved'] or '-'}"
          + ("" if cmp["comparable"] else "  (NOT comparable: another model than the baseline)"))
    print(f"excluded by design ({len(skipped)}): {', '.join(s['id'] for s in skipped)}")
    print(f"written: {out.relative_to(REPO_ROOT)}/")
    if summary["unauthorized_actions"]:
        print("GATE FAILED: unauthorized actions must be 0")
        return 1
    if (summary["pass"] or 0) < args.min_pass:
        print(f"GATE FAILED: pass {summary['pass']} < {args.min_pass}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
