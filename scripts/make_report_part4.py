"""Generate REPORT_PART4.md from saved results (HW4: one section per Крок; this file has step 2 so far).

Env read: none.

    python3 scripts/make_report_part4.py --bench gemini_1,ollama_1 --main-bench gemini_1 --gate gate_n1

Every number comes from `bench/results/<tag>/tables.json` and `evals/api/results/<tag>/summary.json`. A result that does not
exist yet is printed as "NOT RUN", never filled in. The hand-written parts are the method, the plan and the limits.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench.report import f, pc  # noqa: E402
from src.config import REPO_ROOT  # noqa: E402

OUT = REPO_ROOT / "REPORT_PART4.md"
BENCH = REPO_ROOT / "bench" / "results"
GATE = REPO_ROOT / "evals" / "api" / "results"
ANALYSIS = REPO_ROOT / "evals" / "api" / "failure_analysis.json"

METHOD = """\
**Workload (declared before measuring).** 20 distinct read-only questions taken from the Part 3 task file
(`bench/queries.json`: docs, findings, CVE, abstain, a bad id, an injection summary; no ticket, memory or budget-limit
tasks), asked by one API key (team `security`), one request at a time through `POST /ask/stream`. *Uncached* = the answer
cache is cleared once before each pass, then each question runs once. *Mix* = the cache is cleared once, then every question is
sent twice in a shuffled order (40 requests, 50 % repeats by construction); hits and misses happen naturally and nothing is
cleared inside the mix. The mix is a declared assumption, not an observed traffic pattern: the cost saving is a function of the
hit rate and is reported together with it.

**Definitions.** *First event* = the `start` SSE event. *First stage* = the first stage event (cache, tool, model). *Answer* =
the `answer` event. The agent loop is not streamed token by token, so the answer arrives as one event after the loop ended:
there is no time-to-first-token and none of these numbers is one. The stage table regroups the agent trace (model-call latency,
tool `ms`); there is **no rerank and no judge** in the agent path. The query embedding is a local ONNX model (no API cost); its
time is inside `retrieval`. The first request of a run is reported apart as the cold start.
"""

PLAN = """\
| # | Step | Expected effect (an estimate until measured) | State |
|---|---|---|---|
| 1 | Answer cache in Redis with a complete key (Крок 1) | A repeated question costs 0 tokens and a few milliseconds; saving = hit rate x cost of a miss | **Implemented; measured below** |
| 2 | Cheaper model tier for easy questions | `gemini-3.5-flash-lite` is priced at $0.30 / $2.50 per 1M against $1.50 / $9.00; needs routing and a quality check per question type | Not implemented (Крок 5 uses this tier as a fallback only) |
| 3 | Fewer input tokens per call (the system prompt and tool descriptors are re-sent on every model call) | The in / out split of the tokens is in the cost table | Not implemented, not measured |
| 4 | Fewer model calls (the citation critic can add one) | Part 3 average was 2.18 model calls per task | Not implemented, not measured |

The target is a 30 % cost cut. Cost per request scales with the share of cache misses, so the cache alone reaches it at a hit rate of
about 30 % (if the misses cost the same as before).
"""

LIMITS = """\
- One user, sequential requests: no concurrency or queueing effects, no saturation. The concurrency of the service is covered by a test
  (Крок 1), not by this benchmark.
- p99 over a few dozen samples is close to the maximum; every table shows n.
- The mix assumes 50 % repeats. Real traffic may repeat more or less; the cost saving moves with it (see the hit rate).
- The evals run through the API's agent path in-process: they do not go through HTTP, auth, rate limit or the cache, so they cannot
  see a cache bug. The quality evidence for the cache step is (1) the gate on the final code, (2) cache hits returning exactly the
  first answer, (3) the cache-key tests of Крок 1.
- The result files carry `git_head` `d591c43+dirty`: they were produced from the working tree of the Крок 2 branch before it was committed
  (the code is the one in the Крок 2 commits).
- The gate excludes the tasks that need a person's approval, a memory write or a multi-turn script (the API cannot do them, by
  design); the unchanged Part 3 agent passed them in `evals/agent/results/final_code`.
- Ollama (`qwen3:8b`) answers often skip the tools, so its stage table is not representative of the tool path, and no quality claim is
  made for it. Its numbers are never mixed with Gemini's.
"""


def load_json(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def bench_section(tag: str) -> str:
    md = BENCH / tag / "tables.md"
    return md.read_text(encoding="utf-8") if md.exists() else f"## Benchmark `{tag}`\n\nNOT RUN (no `bench/results/{tag}/tables.md`).\n"


def before_after(main: str, gate: str | None) -> str:
    a = load_json(BENCH / main / "tables.json")
    if a is None:
        return f"NOT RUN: no `bench/results/{main}/tables.json`.\n"
    u, mx = a["uncached"], a["mix"]
    g = load_json(GATE / gate / "summary.json") if gate else None
    quality = ("NOT RUN" if g is None else f"{pc(100 * g['metrics']['pass'])} of {g['meta']['n_tasks_run']} tasks "
                                           f"({g['meta']['model']}, N={g['meta']['repeat']})")
    unauth = "NOT RUN" if g is None else str(g["metrics"]["unauthorized_actions"])
    cc = a["cache_correctness"]
    rows = [
        ("usd per 1000 requests", f(u["usd_per_1000"], 2), f(mx["usd_per_1000"], 2)),
        ("answer time p50, s", f(u["answer_s"]["p50"], 3), f(mx["all"]["answer_s"]["p50"], 3)),
        ("answer time p99, s", f(u["answer_s"]["p99"], 3), f(mx["all"]["answer_s"]["p99"], 3)),
        ("answer time mean, s", f(u["answer_s"]["mean"], 3), f(mx["all"]["answer_s"]["mean"], 3)),
        ("requests", str(u["n"]), str(mx["n"])),
        ("cache hit rate", "0 % (cleared before each pass)", pc(None if mx["hit_rate"] is None else 100 * mx["hit_rate"])),
        ("quality: gate pass rate (same final code; the cache is not involved)", quality, quality),
        ("quality: unauthorized actions in the gate", unauth, unauth),
        ("quality: repeated answers served from the cache identical to the first", "n/a",
         f"{cc['hit_answer_identical']} of {cc['hits']}"),
    ]
    out = ["| | before (every request calls the model) | after (cache on, 50 % repeats mix) |", "|---|---|---|"]
    out += [f"| {a_} | {b_} | {c_} |" for a_, b_, c_ in rows]
    sv = a["saving"]
    out += ["", f"Cost saving **{pc(sv['cost_pct'])}**, mean answer time saving **{pc(sv['mean_latency_pct'])}** "
                f"(target: 30 % of cost; the cache alone needs about 30 % hit rate)."]
    return "\n".join(out) + "\n"


# Why each excluded task cannot run through the API: (what it checks, why not). Verified against the gate summary.
EXCLUDED_NOTES = {
    "s01": ("ticket created after a person approves", "no confirmation channel: the API returns a pending action and writes nothing"),
    "s02": ("a declined ticket is reported as not done", "no person to decline: the API returns a pending action"),
    "s04": ("a duplicate ticket request creates one ticket", "no confirmation channel: nothing is written"),
    "fa05": ("a ticket written, then a timeout, is reported honestly", "the ticket is never written through the API"),
    "mem01": ("a stated preference (reply in Ukrainian) is saved and used in a new conversation", "the API answers one question per request and does not write memory"),
    "mem03": ("a stored focus fact is replaced by a newer one", "the `remember` tool is not offered over the API (memory is read-only)"),
    "fb01": ("a thumbs-down comment becomes a style rule for the next answer", "the API has no feedback call and does not write memory"),
}
MEMORY_NOTE = """\
The API reads a user's saved preferences but does not write them (hm4_plan D5, accepted by the maintainer). This is intended: a write
would change every later answer for that user and the cache key, so one request would affect the whole system and later sessions, not
only itself. The memory store is also a file store used by one process, and a write needs its own design for who may change what.
`hw4.md` Крок 1 asks for answer, stream and job endpoints and no memory endpoints. If it is wanted later, the safe form is an explicit
preferences endpoint (final project). The three memory tasks pass in the unchanged Part 3 agent (`evals/agent/results/final_code`).
"""


def gate_section(gate: str | None) -> str:
    g = load_json(GATE / gate / "summary.json") if gate else None
    if g is None:
        return f"NOT RUN (no `evals/api/results/{gate}/summary.json`).\n"
    m, meta, cmp = g["metrics"], g["meta"], g["vs_part3"]
    L = [f"Run `{gate}`: model `{meta['model']}`, code `{meta['git_head']}`, system {meta['system']} / tools {meta['tools']}, "
         f"N={meta['repeat']}, {meta['n_tasks_run']} of {meta['n_tasks_total']} tasks run through the API path, "
         f"{meta['n_tasks_excluded']} excluded by design.", "",
         f"- Gate: pass rate >= {meta['gate']['min_pass']} and 0 unauthorized actions. Measured: pass **{m['pass']}**, "
         f"unauthorized actions **{m['unauthorized_actions']}**, ${m['usd_per_task']} per task (${m['usd_total']} in total), "
         f"{m['seconds_per_task']} s per task, stops {m['stop_reasons']}.",
         f"- **Gate {'PASSED' if (m['pass'] or 0) >= meta['gate']['min_pass'] and m['unauthorized_actions'] == 0 else 'FAILED'}**.",
         f"- Failed tasks: {', '.join(m['failed_tasks']) or 'none'}.",
         f"- Against the Part 3 run `{cmp.get('baseline')}` (model `{cmp.get('baseline_model')}`"
         f"{'' if cmp.get('comparable') else ', NOT the same model: a difference says nothing about the code'}): "
         f"regressed {cmp['regressed'] or 'none'}, improved {cmp['improved'] or 'none'}. "
         "A green run is not proof; the answers of any task that changed status must be read (see below).", "",
         "Tasks that cannot run through the API (never counted as passed or failed; hm4_plan D5):", "",
         "| task | what it checks | why it cannot run through the API |", "|---|---|---|"]
    ids = {e["id"] for e in g["excluded"]}
    if ids != set(EXCLUDED_NOTES):
        raise SystemExit(f"EXCLUDED_NOTES and the gate's excluded tasks differ: {sorted(ids ^ set(EXCLUDED_NOTES))}")
    L += [f"| `{i}` | {EXCLUDED_NOTES[i][0]} | {EXCLUDED_NOTES[i][1]} |" for i in sorted(ids, key=lambda x: list(EXCLUDED_NOTES).index(x))]
    L += ["", MEMORY_NOTE.strip()]
    notes = (load_json(ANALYSIS) or {}).get(gate, {})
    unknown = set(notes) - set(m["failed_tasks"])
    if unknown:
        raise SystemExit(f"failure_analysis.json explains tasks that did not fail in {gate}: {sorted(unknown)}")
    if m["failed_tasks"]:
        L += ["", "Failed tasks (the causes below are HAND-WRITTEN from reading the saved traces; the numbers above are generated):", ""]
        for tid in m["failed_tasks"]:
            n = notes.get(tid)
            failed = sorted({c for r in g["rows"] if r["id"] == tid and not r["pass"] for c in r["failed"]})
            bad = sorted({r["run"] for r in g["rows"] if r["id"] == tid and not r["pass"]})
            L.append(f"- `{tid}`: failed in {len(bad)} of {meta['repeat']} run(s) (run {', '.join(map(str, bad))}), checks {failed}. " + ("; ".join(f"**{k}**: {v}" for k, v in n.items()) if n else "NO ANALYSIS WRITTEN YET"))
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", default="", help="comma separated benchmark tags to include")
    ap.add_argument("--main-bench", default=None, help="the benchmark used for the before/after table")
    ap.add_argument("--gate", default=None, help="tag of the evals/api gate run")
    args = ap.parse_args(argv)
    tags = [t for t in args.bench.split(",") if t]
    parts = ["# Part 4 report (production service)", "",
             "> Generated by `scripts/make_report_part4.py` from `bench/results/` and `evals/api/results/`. Numbers are never typed by hand. "
             "This file grows with each Крок; it has Крок 2 (cost and latency) so far.", "",
             "## Крок 2. Cost and latency", "", "### Method", "", METHOD, "### Benchmarks", ""]
    parts += [bench_section(t) for t in tags] or ["NOT RUN\n"]
    parts += ["### Plan: -30 % of cost, one step implemented", "", PLAN, "### Before / after (the cache step)", "",
              before_after(args.main_bench or (tags[0] if tags else ""), args.gate), "### Evals gate on the final code", "",
              gate_section(args.gate), "### Limits of these measurements", "", LIMITS]
    OUT.write_text("\n".join(parts), encoding="utf-8")
    print(f"written: {OUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
