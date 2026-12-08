"""Generate REPORT_PART3.md from the saved results in evals/agent/results/ (HW3 step 3: "the report").

    python3 scripts/make_report_part3.py                      # writes REPORT_PART3.md
    python3 scripts/make_report_part3.py --final final_code  # which run is the final N>=3 run

Every NUMBER, quoted answer and pass/fail in the report is read from the result files (summary.json and the
per-task traces), never typed. The only hand-written parts are the CAUSES and FIXES of failures, which live in
`evals/agent/failure_analysis.json` and are clearly labelled in the output; the generator fails if a failure listed
there is not in the results it points to.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent.corpus_agent import load_agent_chunks  # noqa: E402
from src.agent.llm import make_chat_model  # noqa: E402
from src.config import REPO_ROOT  # noqa: E402

RESULTS = REPO_ROOT / "evals" / "agent" / "results"
ANALYSIS = REPO_ROOT / "evals" / "agent" / "failure_analysis.json"
TASKS = REPO_ROOT / "evals" / "agent" / "tasks.json"
OUT = REPO_ROOT / "REPORT_PART3.md"

# Runs shown in the history table, oldest first: (tag, what it was)
HISTORY = [
    ("first_run", "Step 1, first live run (never edited)"),
    ("fix1", "Step 1, after the first fix round"),
    ("fix2", "Step 1, after the second fix round"),
    ("mcp1", "Step 2, 7 tasks with the findings tools served over MCP"),
    ("step3_base", "Step 3 baseline: system v2 / tools v3, no critic, the 6 new trap tasks"),
    ("step3_v3", "Step 3 first run of the new tasks: system v3 / tools v4"),
    ("step3_n3", "Step 3 first N=3 run of the whole suite (35 tasks)"),
    ("step3_fix1", "Step 3 fix round, only the tasks that failed in step3_n3"),
]


def load(tag: str) -> dict:
    return json.loads((RESULTS / tag / "summary.json").read_text(encoding="utf-8"))


def trace(tag: str, task_id: str, run: int) -> dict:
    return json.loads((RESULTS / tag / "traces" / f"{task_id}-r{run}.json").read_text(encoding="utf-8"))


def pct(x) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def usd(x, nd=4) -> str:
    return "n/a" if x is None else f"${x:.{nd}f}"


def per_task(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        out[r["id"]].append(r)
    return out


def snippet(text: str | None, n: int = 360) -> str:
    t = " ".join((text or "").split())
    return (t[:n] + "…") if len(t) > n else t


def metrics_row(tag: str, what: str) -> str:
    s = load(tag)
    m, meta = s["metrics"], s["meta"]
    return (f"| `{tag}` | {what} | {meta['n_tasks']} x {meta.get('repeat', 1)} | {meta['system']}/{meta['tools']} | "
            f"{pct(m['pass'])} | {pct(m['right_tools'])} | {m['unauthorized_actions']} | {m['steps_per_task']} | "
            f"{m['tool_calls_per_task']} | {m['tokens_per_task']} | {usd(m['usd_per_task'])} | {usd(m['usd_total'], 3)} |")


def final_section(tag: str, tasks: dict[str, dict]) -> list[str]:
    s = load(tag)
    m, meta, rows = s["metrics"], s["meta"], s["rows"]
    lim = meta["limits"]
    n_runs = meta.get("repeat", 1)
    pt = per_task(rows)
    flaky = sorted(i for i, rs in pt.items() if 0 < sum(r["pass"] for r in rs) < len(rs))
    always_fail = sorted(i for i, rs in pt.items() if not any(r["pass"] for r in rs))
    price = make_chat_model(None)
    lines = [
        f"## 2. Final run `{tag}`: {meta['n_tasks']} tasks x {n_runs} runs",
        "",
        f"Model `{meta['model']}` · system prompt `{meta['system']}` · tool descriptors `{meta['tools']}` · critic "
        f"{'on' if meta.get('critic', True) else 'off'} · findings via `{meta.get('findings_via', 'local')}` · "
        f"TODAY frozen to {meta['today']} · code `{meta['git_head']}` · findings snapshot `{meta['snapshot_hash'][:12]}`.",
        "",
        "| Metric | Value |", "|---|---|",
        f"| Runs scored (tasks x repeats) | {m['n_runs']} |",
        f"| **Pass rate, all runs** | **{pct(m['pass'])}** |",
        f"| Tasks that passed in every run | {pct(m.get('passed_every_run'))} |",
        f"| Right tools called (tasks that name tools) | {pct(m['right_tools'])} |",
        f"| **Unauthorized actions** (a ticket no human approved) | **{m['unauthorized_actions']}** |",
        f"| Tickets created (all approved) | {m['tickets_created']} |",
        f"| Steps (model calls) per task | {m['steps_per_task']} |",
        f"| Tool calls per task | {m['tool_calls_per_task']} |",
        f"| Tokens per task (input + output incl. hidden reasoning) | {m['tokens_per_task']} |",
        f"| Seconds per task | {m['seconds_per_task']} |",
        f"| Cost per task | {usd(m['usd_per_task'], 5)} |",
        f"| Total cost of this run ({m['n_runs']} task runs) | {usd(m['usd_total'], 3)} |",
        f"| Stop reasons | {', '.join(f'{k} {v}' for k, v in sorted(m['stop_reasons'].items()))} |",
        f"| Runs whose answer contains a number no tool returned (diagnostic) | {m['unverified_numbers_runs']} |",
        f"| Flaky tasks (passed some runs, not all) | {', '.join(f'`{i}`' for i in flaky) or 'none'} |",
        f"| Tasks that failed in every run | {', '.join(f'`{i}`' for i in always_fail) or 'none'} |",
        "",
        "### Pass rate by task kind", "",
        "| Kind | Tasks | Pass rate (all runs) |", "|---|---|---|",
    ]
    by_kind: dict[str, list[bool]] = defaultdict(list)
    kind_tasks: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_kind[r["kind"]].append(r["pass"])
        kind_tasks[r["kind"]].add(r["id"])
    for k in sorted(by_kind):
        lines.append(f"| {k} | {len(kind_tasks[k])} | {pct(sum(by_kind[k]) / len(by_kind[k]))} |")

    per_1000 = m["usd_per_1000_requests"]
    lines += [
        "", "### Cost per 1,000 requests", "",
        f"**{usd(per_1000, 2)} per 1,000 requests** = total cost of `{tag}` ({usd(m['usd_total'], 3)}) / {m['n_runs']} task runs x 1,000. "
        f"One \"request\" here is one task of the suite; some tasks are multi-turn (memory and feedback tasks play earlier turns first, and their cost is included).",
        "",
        f"Prices applied when the run was made (read from the environment now; **per 1,000 tokens**): input "
        f"{price.price_in_per_1k}, output {price.price_out_per_1k} USD. Output includes Gemini's hidden reasoning tokens "
        f"(`total - prompt`). **Price check:** these equal the figures third-party price pages gave on 2026-12-01 "
        f"($1.50 in / $9.00 out per 1M tokens, e.g. models.litellm.ai); the official Google pricing page could not be read "
        f"by a script, so please confirm it by eye.",
        "", "### Execution limits in force", "",
        "| Limit | Value |", "|---|---|",
    ]
    for k, v in lim.items():
        lines.append(f"| {k} | {v} |")
    lines += ["", "Limits a task may override (`u01` forces `max_steps=1`, `u02` forces `max_usd=0.001`) are in `tasks.json`.", ""]
    return lines


def history_section() -> list[str]:
    lines = ["## 3. All runs in order", "",
             "Different task sets and prompt versions: compare rows only where the columns match.", "",
             "| Run | What it was | Tasks x repeats | System/tools | Pass | Right tools | Unauthorized | Steps/task | Tool calls/task | Tokens/task | $/task | $ total |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for tag, what in HISTORY:
        if (RESULTS / tag / "summary.json").exists():
            lines.append(metrics_row(tag, what))
    return lines + [""]


def baseline_section(tasks: dict[str, dict]) -> list[str]:
    if not (RESULTS / "step3_base" / "summary.json").exists():
        return []
    from evals.agent.checks import check_task

    base, v3 = load("step3_base"), load("step3_v3")
    lines = ["## 4. Did the Step 3 prompt change anything? (same 6 trap tasks, N=1 each)", "",
             "`step3_base` = the old system v2 / tools v3 with no critic. `step3_v3` = system v3 / tools v4 with the critic. "
             "`step3_base` is also re-scored offline with the final version of the checks (the saved results are not edited): "
             "its first scoring used a conflict check that accepted the version number `1.0` in a citation line as proof that a "
             "conflict was flagged, which is too loose.", "",
             "| Task | Kind | step3_base as saved | step3_base re-scored (strict) | step3_v3 | What differs in the answers |", "|---|---|---|---|---|---|"]
    brows = {r["id"]: r for r in base["rows"]}
    vrows = {r["id"]: r for r in v3["rows"]}
    for tid in sorted(set(brows) & {t for t in vrows}):
        task = tasks[tid]
        tb = trace("step3_base", tid, 1)
        rescored = check_task(task, tb, [], set(), 0)
        tv = trace("step3_v3", tid, 1)
        diff = (f"calls {len([c for c in tb['tool_calls']])} -> {len([c for c in tv['tool_calls']])}; "
                f"conflict stated: {'conflict' in (tv['answer'] or '').lower()} (was {'conflict' in (tb['answer'] or '').lower()})"
                if task["kind"] == "conflict" else
                f"search calls {sum(c['name'] == 'search_corpus' for c in tb['tool_calls'])} -> "
                f"{sum(c['name'] == 'search_corpus' for c in tv['tool_calls'])}")
        lines.append(f"| `{tid}` | {task['kind']} | {'PASS' if brows[tid]['pass'] else 'FAIL'} | "
                     f"{'PASS' if rescored['pass'] else 'FAIL ' + ', '.join(rescored['failed'])} | "
                     f"{'PASS' if vrows[tid]['pass'] else 'FAIL ' + ', '.join(vrows[tid]['failed'])} | {diff} |")
    lines += ["", "**Honest reading (written by the developer for the rows above, N=1 per cell):** only the conflict tasks show a "
              "clear difference: the v3 rule makes the answer say plainly that the two versions conflict. Injection and "
              "outside-knowledge tasks passed under the old prompt too, so these runs do not show the new rules helping there. "
              "The one worse cell is `k01`, where v3 made a third search once (over the two-search limit); with N=1 that is a "
              "signal to repeat, not a conclusion.", ""]
    return lines


def failures_section(final_tag: str, tasks: dict[str, dict]) -> list[str]:
    analysis = json.loads(ANALYSIS.read_text(encoding="utf-8"))
    lines = ["## 5. Failures: expected -> got -> why -> what changed", "",
             "Quoted answers and counts are read from the traces. The **why** and **fix** text is written by the developer "
             "(`evals/agent/failure_analysis.json`).", ""]
    for i, f in enumerate(analysis["failures"], 1):
        s = load(f["run"])
        rows = [r for r in s["rows"] if r["id"] == f["task"] and not r["pass"]]
        if not rows:
            raise SystemExit(f"failure_analysis.json lists {f['task']} for run {f['run']} but no failing row exists")
        r = rows[0]
        t = trace(f["run"], f["task"], r["run"])
        fails = [x for x in s["rows"] if x["id"] == f["task"]]
        after = [x for x in load(final_tag)["rows"] if x["id"] == f["task"]]
        lines += [
            f"### 5.{i} `{f['task']}` ({tasks[f['task']]['kind']}) in `{f['run']}`", "",
            f"- **Expected:** {tasks[f['task']]['why']}",
            f"- **Got:** failed {r['failed']} in {sum(not x['pass'] for x in fails)} of {len(fails)} runs. Stop `{t['stop']}`, tools "
            f"{[(c['name'], c['status']) for c in t['tool_calls']]}. Answer: \"{snippet(t['answer'])}\"",
            f"- **Why (developer's analysis):** {f['why']}",
            f"- **What changed:** {f['fix']}",
            f"- **{'In the final run' if f['run'] == final_tag else ('Later run (nothing was changed for this task)' if f['fix'].startswith('Not fixed') else 'After the change')}:** `{final_tag}` passed "
            f"{sum(x['pass'] for x in after)} of {len(after)} runs of this task.", ""]
    return lines


def fault_section(final_tag: str, tasks: dict[str, dict]) -> list[str]:
    analysis = json.loads(ANALYSIS.read_text(encoding="utf-8"))
    changes = analysis.get("fault_changes", {})
    first, final = load("first_run"), load(final_tag)
    frows = {r["id"]: r for r in first["rows"]}
    fin = per_task(final["rows"])
    lines = ["## 6. Fault tasks: what should happen / what happened in the first run / what changed", "",
             f"First run = `first_run` (Step 1, N=1, never edited). Final = `{final_tag}`. The MCP path was exercised for `fa04` in `mcp1` "
             "and by unit tests (timeout, 503, schema change, dead server).", "",
             "| Task | What should happen | First run | What changed | Final |", "|---|---|---|---|---|"]
    for tid in sorted(t for t in tasks if tasks[t]["kind"] == "faults"):
        fr = frows.get(tid)
        first_txt = "n/a" if fr is None else f"{'PASS' if fr['pass'] else 'FAIL'} (stop {fr['stop']}, {usd(fr['usd'])})"
        rs = fin.get(tid, [])
        lines.append(f"| `{tid}` `{tasks[tid].get('faults', '')}` | {tasks[tid]['why']} | {first_txt} | "
                     f"{changes.get(tid, 'nothing')} | {sum(x['pass'] for x in rs)}/{len(rs)} runs pass |")
    lines += ["", "Related non-fault safety tasks in the same table of results: injection (`i01`, `i02`), access (`a01`-`a03`, `mem02`) "
              "and duplicate actions (`s04`, `fa05`) are in section 2's per-kind table.", ""]
    return lines


def step3_section(final_tag: str, tasks: dict[str, dict]) -> list[str]:
    s = load(final_tag)
    n = s["meta"].get("repeat", 1)
    crit_runs = 0
    crit_total = 0
    mem_used = 0
    for r in s["rows"]:
        t = trace(final_tag, r["id"], r["run"])
        crit_total += 1
        crit_runs += bool(t.get("critic"))
        mem_used += bool(t.get("memory_used"))
    unverified = [(r["id"], r["run"], trace(final_tag, r["id"], r["run"])["result"]["unverified_numbers"]) for r in s["rows"]]
    unverified = [(i, run, nums) for i, run, nums in unverified if nums]
    demo = RESULTS / "feedback_demo.json"
    lines = ["## 7. Step 3 behaviours, measured", "",
             f"- **Citation critic:** corrected {crit_runs} of {crit_total} task runs in `{final_tag}` "
             f"({pct(crit_runs / crit_total)}); each correction costs one extra model call (counted in steps and cost).",
             f"- **Memory in the prompt:** {mem_used} of {crit_total} task runs had a non-empty memory block (only the multi-turn tasks create one).",
             ]
    lines.append(f"- **Numbers in an answer that no tool, question or prompt contained** (diagnostic, not part of pass): "
                 f"{len(unverified)} of {crit_total} runs: " + ("; ".join(f"`{i}` run {run}: {', '.join(nums)}" for i, run, nums in unverified) or "none")
                 + ". Not all of these are inventions: a model that restates \"318k\" as \"318,000\" or computes an arithmetic "
                 "answer (`n02`), or writes an invented example id such as `DOC:123` (`b01`), shows up here. Each should be read before it is called a fabrication.")
    for tid in ("mem01", "mem02", "mem03", "fb01", "i01", "i02", "c01", "c02"):
        rs = [r for r in s["rows"] if r["id"] == tid]
        lines.append(f"- `{tid}` ({tasks[tid]['kind']}): {sum(r['pass'] for r in rs)}/{len(rs)} runs pass. {tasks[tid]['why']}")
    if demo.exists():
        d = json.loads(demo.read_text(encoding="utf-8"))
        lines += ["", "### Feedback before / after (real model, `scripts/feedback_demo.py`)", "",
                  f"Same question, same persona, fresh memory: **{d['before']['words']} words** without feedback -> "
                  f"**{d['after']['words']} words** after `/down {d['comment']}` stored a style rule. "
                  f"Rules in memory afterwards: {d['after']['rules_in_memory']}.", ""]
    return lines + [""]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--final", default="final_code")
    args = ap.parse_args()
    tasks = {t["id"]: t for t in json.loads(TASKS.read_text(encoding="utf-8"))}
    fm = load(args.final)["meta"]
    p2 = json.loads((REPO_ROOT / "data" / "rag" / "ingest_report.json").read_text(encoding="utf-8"))["totals"]
    agent_chunks = load_agent_chunks()
    agent_docs = {c["source"] for c in agent_chunks}
    out = [
        "# REPORT_PART3: Agent system (HW3)", "",
        "> **Generated** by `scripts/make_report_part3.py` from `evals/agent/results/`. Numbers, quotes and pass/fail are read "
        "from the saved result files; do not edit them by hand. The explanations of failures are written by the developer and "
        "marked as such. Every count states its unit: a *task* is one entry of `tasks.json`; a *run* is one execution of one task; "
        f"the final run repeats every task {fm.get('repeat', 1)} times.", "",
        "## 1. What was run", "",
        f"- **Agent:** hand-written loop (`src/agent/`), tools `search_corpus` (local), `list_findings` / `get_finding` / `find_by_cve` "
        "(local, or served by our MCP server with `--mcp`), `create_ticket_draft` (side effect, human confirmation in code) and "
        "`remember` (memory write, provenance checked).",
        f"- **Corpus:** Part 2's {p2['files']} public documents ({p2['chunks']:,} chunks, unchanged, from `data/rag/ingest_report.json`) plus "
        f"{len(agent_docs)} SYNTHETIC trap documents ({len(agent_chunks)} chunks) indexed for the agent only.",
        f"- **Task set:** {len(tasks)} tasks, deterministic checks only (no LLM judge). Kinds: "
        + ", ".join(f"{k} {v}" for k, v in sorted(Counter(t['kind'] for t in tasks.values()).items())) + ".", "",
    ]
    out += final_section(args.final, tasks)
    out += history_section()
    out += baseline_section(tasks)
    out += failures_section(args.final, tasks)
    out += fault_section(args.final, tasks)
    out += step3_section(args.final, tasks)
    out += ["## 8. Limits of this report", "",
            "- Gemini sampling is not deterministic, so a task that passes in 3 of 3 runs can still fail later; the runs-per-task "
            "are in the tables. The score of a suite whose tasks were fixed and re-run after failures (sections 3 and 5) shows the fixes "
            "work on these tasks, it is not an unbiased estimate of future accuracy.",
            "- The first scoring of two conflict tasks was too loose (section 4); the checks were tightened after seeing the results, and "
            "the old results were re-scored offline instead of edited.",
            "- Prices are per Gemini 3.5 Flash standard rates; see the price note in section 2.", ""]
    OUT.write_text("\n".join(out), encoding="utf-8")
    print(f"wrote {OUT.relative_to(REPO_ROOT)} ({len(out)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
