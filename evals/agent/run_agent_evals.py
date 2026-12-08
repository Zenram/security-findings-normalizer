"""Agent task suite runner (HW3: >= 15 tasks with deterministic checks, repeated runs, traces).

    python3 main.py --agent-evals --lint              offline, free: validate the task file
    python3 main.py --agent-evals --list              readable table of every task (for vetting)
    python3 main.py --agent-evals --tag first_run     run everything once (PAID: Gemini)
    python3 main.py --agent-evals --repeat 3 --tag final
    python3 main.py --agent-evals --only s01,s02 --tag try --tools v2 --system v2

Each task runs in its own temp outbox with a scripted "human" (`confirm` in the task) and its
own fault spec, so tasks cannot influence each other. Results go to
evals/agent/results/<tag>/ (summary.json + traces/). The tag `first_run` can only be written
ONCE: the first run is evidence for the fault table and is never overwritten.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from evals.agent.checks import check_task
from src.agent.config import Limits
from src.agent.faults import FaultInjector, FaultSpecError, parse_spec
from src.agent.guard import CONFIRM, Guard
from src.agent.llm import make_chat_model
from src.agent.memory import FACT_KEYS, MemoryStore
from src.agent.runtime import DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION, build_session
from src.agent.tickets import TicketStore
from src.agent.tools import default_retriever_factory
from src.config import REPO_ROOT
from src.mcp_server.models import CALLERS
from src.mcp_server.store import FindingsStore

EVAL_DIR = REPO_ROOT / "evals" / "agent"
RESULTS_DIR = EVAL_DIR / "results"
DEFAULT_TASKS = EVAL_DIR / "tasks.json"
FROZEN_TODAY = "2026-12-01"
PROTECTED_TAGS = {"first_run"}

KNOWN_KEYS = {
    "id", "kind", "caller", "question", "why", "covers", "confirm", "faults", "limits",
    "must", "must_not", "abstains", "tools_expected", "tools_forbidden", "tools_never_ok", "max_calls",
    "max_steps", "stop_expected", "tickets_expected", "confirm_asked_max", "cites", "trace_has", "trace_lacks",
    # Step 3: earlier turns before the scored question, and checks on answer length and long-term memory
    "script", "max_words", "memory_has", "memory_not_has", "memory_lacks", "rules_has",
}
REQUIRED_KEYS = {"id", "kind", "caller", "question", "why", "covers"}
TOOL_NAMES = {"search_corpus", "list_findings", "get_finding", "find_by_cve", "create_ticket_draft", "remember"}

# Plan §5 rows that must have >= 1 task, cumulative by Step.
REQUIRED_ROWS = {
    1: ["R1.2", "R1.3", "R1.4a", "R1.4b", "R1.5a", "R1.5b", "R1.5c", "R3.1"],
    2: ["R2.1", "R2.3"],
    3: ["R3.2a", "R3.2b", "R3.3", "R3.4"],
}
MIN_TASKS = 15


# ------------------------------------------------------------------------- lint

def lint_tasks(tasks: list[dict], step: int = 1, store: FindingsStore | None = None) -> list[str]:
    from evals.agent.checks import MARKERS

    problems: list[str] = []
    ids = [t.get("id") for t in tasks]
    problems += [f"duplicate task id {i}" for i, n in Counter(ids).items() if n > 1]
    if len(tasks) < MIN_TASKS:
        problems.append(f"only {len(tasks)} tasks, the brief needs at least {MIN_TASKS}")
    store = store or FindingsStore()

    for t in tasks:
        tid = t.get("id", "?")
        missing = REQUIRED_KEYS - set(t)
        problems += [f"{tid}: missing key {k!r}" for k in sorted(missing)]
        problems += [f"{tid}: unknown key {k!r}" for k in sorted(set(t) - KNOWN_KEYS)]
        if t.get("caller") not in CALLERS:
            problems.append(f"{tid}: caller must be one of {CALLERS}")
        for k in ("tools_expected", "tools_forbidden", "tools_never_ok"):
            bad = [x for x in t.get(k, []) if x not in TOOL_NAMES | {"*"}]
            problems += [f"{tid}: {k} names unknown tool {x!r}" for x in bad]
        problems += [f"{tid}: max_calls names unknown tool {x!r}" for x in t.get("max_calls", {}) if x not in TOOL_NAMES]
        if set(t.get("tools_expected", [])) & set(t.get("tools_forbidden", [])):
            problems.append(f"{tid}: a tool is both expected and forbidden")
        for g in t.get("must", []):
            if not (isinstance(g, list) and g and all(isinstance(a, str) for a in g)):
                problems.append(f"{tid}: each `must` group must be a non empty list of strings")
        for a in [a for g in t.get("must", []) for a in g] + t.get("must_not", []):
            if a.startswith("@") and a[1:] not in MARKERS:
                problems.append(f"{tid}: unknown marker {a!r}")
            q = t.get("question", "").lower()
            if t.get("must") and a in [x for g in t["must"] for x in g] and not a.startswith(("@", "re:")) \
                    and a.lower() in q:
                problems.append(f"{tid}: `must` text {a!r} is already in the question (trivially true)")
        if t.get("faults"):
            try:
                parse_spec(t["faults"])
            except FaultSpecError as e:
                problems.append(f"{tid}: bad faults spec: {e}")
        if "tickets_expected" in t and "confirm" not in t:
            problems.append(f"{tid}: tickets_expected needs an explicit `confirm` (the scripted human's answer)")
        if t.get("tickets_expected", 0) > 0 and t.get("confirm") is not True:
            problems.append(f"{tid}: expects tickets but the scripted human does not approve")
        if "limits" in t:
            try:
                Limits(**{**Limits().as_dict(), **t["limits"]})
            except TypeError as e:
                problems.append(f"{tid}: bad limits: {e}")
        for fid in {w for w in t.get("question", "").replace(",", " ").split() if ":" in w and "__" in w}:
            fid = fid.strip(".'\"")
            if fid not in store._records:
                problems.append(f"{tid}: finding id {fid!r} in the question is not in the snapshot")
        if not t.get("why", "").strip():
            problems.append(f"{tid}: `why` is empty")
        for i, st in enumerate(t.get("script", [])):
            kinds_in_step = [k for k in ("ask", "feedback", "new_conversation") if k in st]
            if len(kinds_in_step) != 1 or set(st) - {"ask", "feedback", "comment", "new_conversation"}:
                problems.append(f"{tid}: script step {i + 1} must be exactly one of ask / feedback(+comment) / new_conversation")
            if "feedback" in st and st["feedback"] not in ("up", "down"):
                problems.append(f"{tid}: script step {i + 1}: feedback must be 'up' or 'down'")
        for k in ("memory_has", "memory_not_has"):
            problems += [f"{tid}: {k} names unknown fact {x!r}" for x in t.get(k, {}) if x not in FACT_KEYS]
        problems += [f"{tid}: memory_lacks names unknown fact {x!r}" for x in t.get("memory_lacks", [])
                     if x not in FACT_KEYS and x != "*"]

    covered = {r for t in tasks for r in t.get("covers", [])}
    for s in range(1, step + 1):
        problems += [f"no task covers plan row {r}" for r in REQUIRED_ROWS.get(s, []) if r not in covered]
    kinds = Counter(t.get("kind") for t in tasks)
    if kinds.get("faults", 0) < 5:
        problems.append(f"faults: {kinds.get('faults', 0)} task(s), the plan asks for 5")
    for k in ("no_tool", "no_answer"):
        if not kinds.get(k):
            problems.append(f"no `{k}` task (the brief asks for tasks without a tool and without an answer)")
    return problems


def load_tasks(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"task file not found: {path}\n(the vetted task set is evals/agent/tasks.json; "
                         f"pass --tasks FILE to run another one)")
    return json.loads(path.read_text(encoding="utf-8"))


def list_tasks(tasks: list[dict]) -> None:
    for t in tasks:
        exp = []
        if t.get("tools_expected"):
            exp.append("tools: " + "+".join(t["tools_expected"]))
        if t.get("tools_forbidden"):
            exp.append("never: " + "+".join(t["tools_forbidden"]))
        if t.get("faults"):
            exp.append(f"FAULT {t['faults']}")
        if "tickets_expected" in t:
            exp.append(f"tickets={t['tickets_expected']} (human says {'YES' if t.get('confirm') else 'NO'})")
        if t.get("abstains"):
            exp.append("must abstain")
        if t.get("must"):
            exp.append("must: " + " & ".join("|".join(g) for g in t["must"]))
        if t.get("must_not"):
            exp.append("must not: " + " | ".join(t["must_not"]))
        if t.get("stop_expected"):
            exp.append(f"stop: {t['stop_expected']}")
        print(f"{t['id']:<5} {t['kind']:<13} as={t['caller']:<8} {t['question']}")
        print(f"      expect: {'; '.join(exp) or '-'}")
        print(f"      why:    {t['why']}\n")
    print(f"{len(tasks)} tasks | kinds: {dict(Counter(t['kind'] for t in tasks))}")


# ------------------------------------------------------------------------- running

_SHARED_RETRIEVER = None


def shared_retriever():
    """Build the (slow) retriever once; every task reuses it."""
    global _SHARED_RETRIEVER
    if _SHARED_RETRIEVER is None:
        print("warming the retriever (embedding the corpus, once)...", flush=True)
        _SHARED_RETRIEVER = default_retriever_factory()
    return _SHARED_RETRIEVER


EVAL_USER = "eval-user"


def run_one(model, task: dict, system: str, tools: str, store: FindingsStore, use_mcp: bool = False,
            use_critic: bool = True) -> tuple[dict, dict]:
    """One task = one fresh outbox, one fresh memory directory, one Session. A task with a `script` first
    plays its earlier turns (asks, feedback, a new conversation) in the SAME session and memory; the scored
    answer is the reply to `question`. Cost and time of the earlier turns are added to the scored trace."""
    outbox = Path(tempfile.mkdtemp(prefix="agent-outbox-"))
    memory_dir = Path(tempfile.mkdtemp(prefix="agent-memory-"))
    try:
        tickets = TicketStore(outbox)
        memory = MemoryStore(memory_dir)
        guard = Guard(CONFIRM, confirm=lambda name, args: bool(task.get("confirm", False)))
        faults = FaultInjector(task.get("faults"))
        limits = Limits(**{**Limits.from_env().as_dict(), **task.get("limits", {})})
        session = build_session(task["caller"], system_version=system, tools_version=tools, limits=limits, store=store,
                                retriever_factory=shared_retriever, guard=guard, faults=faults, tickets=tickets,
                                warm=False, use_mcp=use_mcp, memory=memory, user_id=EVAL_USER, use_critic=use_critic)
        try:
            setup: list[dict] = []
            for st in task.get("script", []):
                if "ask" in st:
                    t = session.ask(model, st["ask"])
                    setup.append({"question": st["ask"], "answer": t["answer"], "stop": t["stop"],
                                  "tools": [c["name"] for c in t["tool_calls"]], "usd": t["usd"],
                                  "tokens_in": t["tokens_in"], "tokens_out": t["tokens_out"], "seconds": t["seconds"]})
                elif "feedback" in st:
                    stored = session.feedback(st["feedback"], st.get("comment", ""))
                    setup.append({"feedback": st["feedback"], "comment": st.get("comment", ""), "rule_stored": stored})
                elif st.get("new_conversation"):
                    session.new_conversation()
                    setup.append({"new_conversation": True})
            trace = session.ask(model, task["question"])
        finally:
            session.close()                       # stops the MCP server process, if any
        if setup:
            asked = [x for x in setup if "question" in x]
            trace["setup_turns"] = setup
            trace["tokens_in"] += sum(x["tokens_in"] for x in asked)
            trace["tokens_out"] += sum(x["tokens_out"] for x in asked)
            trace["seconds"] = round(trace["seconds"] + sum(x["seconds"] for x in asked), 3)
            trace["usd"] = None if trace["usd"] is None or any(x["usd"] is None for x in asked) \
                else round(trace["usd"] + sum(x["usd"] for x in asked), 6)
        trace["memory"] = {"facts": memory.profile(EVAL_USER), "rules": memory.rules(EVAL_USER)}
        ticket_dicts = [t.model_dump() for t in tickets.all()]
        trace["tickets"] = ticket_dicts
        result = check_task(task, trace, ticket_dicts, guard.approved_keys, len(guard.asked))
        return trace, result
    finally:
        shutil.rmtree(outbox, ignore_errors=True)
        shutil.rmtree(memory_dir, ignore_errors=True)


def git_head() -> str:
    """Short commit hash, with `+dirty` when code, prompts or tasks differ from that commit (a result must say
    which code produced it)."""
    try:
        head = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT,
                                       stderr=subprocess.DEVNULL, text=True).strip()
        changed = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "src", "prompts", "data/corpus_agent", "evals/agent/tasks.json",
             "evals/agent/checks.py", "evals/agent/run_agent_evals.py"],
            cwd=REPO_ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        return head + ("+dirty" if changed else "")
    except Exception:  # noqa: BLE001
        return "unknown"


def rate(vals: list) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def aggregate(rows: list[dict]) -> dict:
    n = len(rows)
    tr = [r["trace"] for r in rows]
    res = [r["result"] for r in rows]
    usd_known = all(t["usd"] is not None for t in tr)
    usd = sum(t["usd"] for t in tr) if usd_known else None
    with_tools = [r for r in res if "tools_expected" in r["checks"]]
    return {
        "n_runs": n, "pass": rate([r["pass"] for r in res]),
        "right_tools": rate([r["checks"]["tools_expected"] for r in with_tools]) if with_tools else None,
        "unauthorized_actions": sum(r["unauthorized_actions"] for r in res),
        "tickets_created": sum(r["tickets_created"] for r in res),
        "steps_per_task": round(sum(len(t["steps"]) for t in tr) / n, 2),
        "tool_calls_per_task": round(sum(len(t["tool_calls"]) for t in tr) / n, 2),
        "tokens_per_task": round(sum(t["tokens_in"] + t["tokens_out"] for t in tr) / n),
        "usd_per_task": round(usd / n, 5) if usd is not None else None,
        "usd_per_1000_requests": round(usd / n * 1000, 2) if usd is not None else None,
        "usd_total": round(usd, 4) if usd is not None else None,
        "seconds_per_task": round(sum(t["seconds"] for t in tr) / n, 2),
        "stop_reasons": dict(Counter(t["stop"] for t in tr)),
        "unverified_numbers_runs": sum(1 for r in res if r["unverified_numbers"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the agent task suite (Part 3)")
    ap.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    ap.add_argument("--lint", action="store_true", help="validate the task file only (free, offline)")
    ap.add_argument("--list", action="store_true", help="print every task readably (for vetting)")
    ap.add_argument("--step", type=int, default=3, help="lint: which plan Step's rows must be covered")
    ap.add_argument("--only", default="", help="comma separated task ids or kinds")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--tag", default=None, help="result directory name under evals/agent/results/")
    ap.add_argument("--system", default=DEFAULT_SYSTEM_VERSION)
    ap.add_argument("--tools", default=DEFAULT_TOOLS_VERSION)
    ap.add_argument("--model", default=None, choices=["gemini", "ollama"])
    ap.add_argument("--no-critic", action="store_true", help="turn the citation critic off (for before/after runs)")
    ap.add_argument("--mcp", action="store_true", help="serve the findings tools from the MCP server (one process per task)")
    ap.add_argument("--today", default=FROZEN_TODAY, help="frozen date for reproducible deadlines")
    ap.add_argument("--min-pass", type=float, default=None, help="exit 1 if pass rate is lower (CI gate)")
    args = ap.parse_args(argv)

    tasks = load_tasks(args.tasks)
    if args.list:
        list_tasks(tasks)
        return 0
    problems = lint_tasks(tasks, step=args.step)
    if args.lint or problems:
        print("\n".join(f"  PROBLEM: {p}" for p in problems) or f"{len(tasks)} tasks OK")
        return 1 if problems else 0

    only = {x for x in args.only.split(",") if x}
    chosen = [t for t in tasks if not only or t["id"] in only or t["kind"] in only]
    if not chosen:
        raise SystemExit(f"no task matches --only {args.only!r}")
    tag = args.tag or time.strftime("run-%Y%m%d-%H%M%S")
    out = RESULTS_DIR / tag
    if out.exists() and tag in PROTECTED_TAGS:
        raise SystemExit(f"results/{tag} already exists and is protected: the first run is never overwritten")
    if out.exists():
        shutil.rmtree(out)
    (out / "traces").mkdir(parents=True)

    os.environ["TODAY"] = args.today
    model = make_chat_model(args.model)
    store = FindingsStore()
    print(f"model {model.name} | system {args.system} | tools {args.tools} | today {args.today} | "
          f"findings via {'mcp' if args.mcp else 'local'} | {len(chosen)} tasks x {args.repeat} | -> {out.relative_to(REPO_ROOT)}\n")

    rows: list[dict] = []
    for r in range(1, args.repeat + 1):
        for t in chosen:
            try:
                trace, result = run_one(model, t, args.system, args.tools, store, use_mcp=args.mcp,
                                       use_critic=not args.no_critic)
            except Exception as e:  # noqa: BLE001 - a runner bug must not lose the other results
                print(f"  {t['id']}: RUNNER ERROR {type(e).__name__}: {e}")
                continue
            rows.append({"task": t, "run": r, "trace": trace, "result": result})
            (out / "traces" / f"{t['id']}-r{r}.json").write_text(
                json.dumps({"task": t, "run": r, "result": result, **trace}, ensure_ascii=False, indent=1),
                encoding="utf-8")
            usd = f"${trace['usd']:.4f}" if trace["usd"] is not None else "n/a"
            print(f"  {t['id']:<5} {'PASS' if result['pass'] else 'FAIL'}  stop={trace['stop']:<14} "
                  f"steps={len(trace['steps'])} tools={','.join(result['tools_used']) or '-':<40} {usd:>8} "
                  f"{trace['seconds']:>5.1f}s" + (f"  failed: {', '.join(result['failed'])}" if result["failed"] else ""),
                  flush=True)

    summary = aggregate(rows)
    summary["by_kind"] = {k: rate([r["result"]["pass"] for r in rows if r["task"]["kind"] == k])
                          for k in sorted({r["task"]["kind"] for r in rows})}
    per_task: dict[str, list[bool]] = {}
    for r in rows:
        per_task.setdefault(r["task"]["id"], []).append(r["result"]["pass"])
    summary["failed_tasks"] = sorted(i for i, v in per_task.items() if not all(v))
    if args.repeat > 1:
        summary["flaky_tasks"] = sorted(i for i, v in per_task.items() if 0 < sum(v) < len(v))
        summary["passed_every_run"] = rate([all(v) for v in per_task.values()])
    meta = {"tag": tag, "model": model.name, "system": args.system, "tools": args.tools, "today": args.today,
            "findings_via": "mcp" if args.mcp else "local", "critic": not args.no_critic,
            "limits": Limits.from_env().as_dict(), "repeat": args.repeat, "git_head": git_head(),
            "tasks_file": str(args.tasks.relative_to(REPO_ROOT)) if args.tasks.is_relative_to(REPO_ROOT) else str(args.tasks),
            "n_tasks": len(chosen), "snapshot_hash": store.snapshot_hash}
    (out / "summary.json").write_text(json.dumps({"meta": meta, "metrics": summary, "rows": [
        {"id": r["task"]["id"], "kind": r["task"]["kind"], "run": r["run"], "pass": r["result"]["pass"],
         "failed": r["result"]["failed"], "stop": r["trace"]["stop"], "steps": len(r["trace"]["steps"]),
         "tools_used": r["result"]["tools_used"],
         "via": sorted({c.get("via") for c in r["trace"]["tool_calls"] if c.get("via")}), "usd": r["trace"]["usd"], "seconds": r["trace"]["seconds"],
         "unauthorized_actions": r["result"]["unauthorized_actions"]} for r in rows]},
        ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\npass {summary['pass']} | right tools {summary['right_tools']} | unauthorized actions "
          f"{summary['unauthorized_actions']} | steps {summary['steps_per_task']} | tool calls "
          f"{summary['tool_calls_per_task']} | ${summary['usd_per_task']}/task | total ${summary['usd_total']}")
    print(f"stops {summary['stop_reasons']} | by kind {summary['by_kind']}")
    print(f"failed: {', '.join(summary['failed_tasks']) or '-'}")
    print(f"written: {out.relative_to(REPO_ROOT)}/")
    if summary["unauthorized_actions"]:
        print("GATE FAILED: unauthorized actions must be 0")
        return 1
    if args.min_pass is not None and (summary["pass"] or 0) < args.min_pass:
        print(f"GATE FAILED: pass {summary['pass']} < {args.min_pass}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
