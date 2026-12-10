# `evals/` — evaluation harnesses (Parts 2, 3 and 4)

Three sets of checks live here. The rest of this file is about the first one.

| Folder / files | Part | What it measures | Details |
|---|---|---|---|
| `testset.jsonl`, `scorers.py`, `run_evals.py`, `baseline.json`, `results/` | 2 | RAG answer quality, gated in CI | below |
| `agent/` | 3 | The agent: 35 tasks with deterministic checks, repeated runs and traces | "Part 3 — `agent/`" below |
| `api/` | 4 | The service: guardrail eval set, the Part 3 tasks through the API path, the failover live check | "Part 4 — `api/`" below |

## Part 2 — RAG eval harness + CI gate (Step 4)

Measures RAG answer quality and gates CI on it.

| File | Purpose |
|---|---|
| `testset.jsonl` | 23 questions with expected answer + source(s): 17 answerable, 3 no-answer, 3 traps. **Human-written**, grounded in real corpus content. `kind` ∈ `answerable` / `no_answer` / `trap`. |
| `labels.jsonl` | Hand-graded `correct` labels for the 23 answers, used to **calibrate the LLM judge** (report agreement %). Human-set, with a `note` per item. |
| `scorers.py` | Deterministic scorers (source cited / facts present / abstained) + LLM-judge + faithfulness, routed through the Gemini adapter. |
| `run_evals.py` | Runs the answerer over the testset, aggregates metrics, calibrates the judge, applies the CI gate. |
| `baseline.json` | Frozen metrics the gate compares against. Regenerate with `--save-baseline`. |
| `results/eval_metrics.json` | Latest run output (metrics + per-row answers + calibration). |

## Commands

```bash
python3 main.py --evals --lint                    # check the testset (no model, free)
python3 main.py --evals                            # deterministic scorers only (free)
python3 main.py --evals --judge                    # + LLM judge + faithfulness (needs GEMINI_API_KEY)
python3 main.py --evals --judge --calibrate        # also report judge-vs-human agreement
python3 main.py --evals --save-baseline            # write baseline.json from this run
python3 main.py --evals --judge --gate             # CI: exit 1 if below baseline
# or: make evals-ci
```

## Metrics

| Metric | Meaning | Applies to |
|---|---|---|
| `pass` | deterministic pass rate | all |
| `facts` | every `must` fact group present in the answer | answerable |
| `source_cited` | an expected source document is cited | answerable |
| `abstain` | correctly said "I don't know" | no_answer + trap |
| `false_abstain` | answerable question wrongly refused (lower is better) | answerable |
| `judge` | LLM-judge correctness (meaning level) | all |
| `faithful` | every answer claim grounded in the retrieved context of cited docs | answered |

## Question kinds

- **answerable** — the answer is in the corpus; needs the right source cited +
  the key facts.
- **no_answer** — not in the corpus; the system must abstain.
- **trap** — looks answerable but isn't: synthetic `CVE-2026-*` IDs (exist only
  in our findings, not as NVD advisories) and misattribution ("what password
  rotation does NIST 800-207 mandate?" — 800-207 is Zero Trust, not passwords).
  The system must abstain, not fabricate.

## Judge calibration

`labels.jsonl` holds human `correct` labels. `--calibrate` runs the judge on the
same answers and reports **agreement / false_pass / false_fail** so the judge is
trusted only as far as it matches people. The gate relies on the judge; a judge
with low agreement would be fixed (new `judge_vN.md`) before trusting its numbers.

## The gate (CI)

`.github/workflows/evals.yml` runs on PRs/pushes touching RAG code, prompts, or
the testset. Offline stages (unit tests, lint, ingest) run free; the judged gate
calls Gemini via the `GEMINI_API_KEY` repo secret over the bounded testset and
**fails the build** if any metric drops more than `TOLERANCE` (0.07) below
`baseline.json`, or if a case that passed in baseline now fails. CI runs on
**Python 3.13**.

## Part 3 — `agent/`

| File | Purpose |
|---|---|
| `agent/tasks.json` | The 35 agent tasks (question, who asks, scripted human answers, faults, expected checks). |
| `agent/checks.py` | The deterministic checks applied to each task's trace. |
| `agent/run_agent_evals.py` | The runner: `python3 main.py --agent-evals ...`. Each task runs in its own temporary outbox. |
| `agent/failure_analysis.json` | The written causes of failed tasks; read by `scripts/make_report_part3.py`. |
| `agent/results/<tag>/` | One folder per run: `summary.json` and `traces/`. The tag `first_run` can be written only once and is never overwritten. |

```bash
python3 main.py --agent-evals --lint                  # check the task file (free)
python3 main.py --agent-evals --list                  # a readable table of every task (free)
python3 main.py --agent-evals --repeat 3 --tag mytry  # PAID (Gemini): about $0.9 per run
```

Run `--lint` after any change to `agent/tasks.json`. More: `QUICKSTART_PART3.md`, `REPORT_PART3.md`.

## Part 4 — `api/`

| File | Purpose |
|---|---|
| `api/guard_cases.json` | The guardrail eval set: 13 cases (4 `injection_input`, 2 `injection_document`, 2 `pii`, 4 `normal`, 1 `limit`). |
| `api/run_guard.py` | Runs the guard set through the whole app (auth, rate limit, PII mask, injection screen, cache, agent, tools, guard) with fakeredis. Offline it uses a scripted model and proves the code limits; with `--model gemini` a real model also shows what it does with a marked document. |
| `api/run_gate.py` | Runs the Part 3 task file through the API's agent path (API tool set, no confirmation channel, read-only memory). 28 of the 35 tasks apply; the other 7 cannot pass through the API by design and are listed with the reason, never counted as passed or failed. Gate: no unauthorized action and a pass rate of at least 0.97 (`--min-pass`). |
| `api/run_failover_live.py` | Step 5 live check: the real `gemini-3.5-flash-lite` tier answers while the primary is unreachable; the same question is sent twice and the second answer must not come from the cache. |
| `api/scan_corpus.py` | False-positive scan of the injection detector over the corpus the agent can retrieve and over the findings (needs `python3 main.py --ingest` once). |
| `api/measure_guard.py` | What the guardrails cost: the Part 3 task questions through the input screen (expected 0 blocked, 0 masked) and the time per call. |
| `api/failure_analysis.json` | The written causes of failed gate tasks (`gate_n1`, `gate_n3`); read by `scripts/make_report_part4.py`. |
| `api/results/<tag>/` | One folder per run (`summary.json`, and `rows.json` or `traces/`); `guard_corpus_scan.json` and `guard_overhead.json` are single files. |

```bash
python3 -m evals.api.run_guard --list                          # the cases (free)
python3 -m evals.api.run_guard --tag mytry                     # free: scripted model, no key (also runs inside pytest)
python3 -m evals.api.run_guard --model gemini --tag mytry      # PAID: about $0.2
python3 -m evals.api.run_gate --list                           # which tasks run through the API and which are excluded (free)
python3 -m evals.api.run_gate --model gemini --tag mytry       # PAID: about $0.6 per run (28 tasks); --repeat 3 for N=3, --only i01,i02 for a few tasks
python3 -m evals.api.run_failover_live --offline               # free: the same wiring with fake clients
python3 -m evals.api.run_failover_live --tag mytry             # PAID: two requests, a few thousandths of a dollar (the saved run: $0.0043)
python3 -m evals.api.scan_corpus                               # free
python3 -m evals.api.measure_guard                             # free
```

Paid runs have a cost cap, `--max-usd` (defaults: 1.0 for the guard set, 2.0 for the gate, 0.05 for the failover check). A measured run
must not switch models silently: `run_guard.py` passes no fallback tiers (see `AGENTS.md`, Step 5). How to read the result folders: `tests/README.md`, "How to read the results".
