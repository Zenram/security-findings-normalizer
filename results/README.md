# `results/` — Part 1 run outputs, and a map of every other results folder

This folder holds what the **Part 1** pipeline (`python3 main.py`) wrote, plus `observability/`, the saved logs of the Part 4 service demos. Results of the later parts live next to the code that produces
them (table at the bottom). All of it is committed evidence: a number in a report must come from one of these files.

## What is in this folder

| Path | What it is | Written by | Read by |
|---|---|---|---|
| `raw/<model>__<prompt>__<sampling>.json` | One file per grid cell: the per-document extraction results for the **golden set** (status, findings, repaired?, error, normalization flags, latency, tokens). 12 files = 2 models (`gemini`, `ollama`) × 3 prompts (`v1`-`v3`) × 2 samplings (`deterministic`, `sampled`). | `python3 main.py` | `--rescore`, the report |
| `metrics.json` | Aggregated metrics per grid cell: % valid JSON, finding precision / recall, field accuracy, hallucination rate, latency p50 / p95, tokens. | `python3 main.py`, `--rescore` | `REPORT_PART1.md` |
| `REPORT_DATA.json` | The compact table feed (one row per cell, plus cost per 1,000 documents and the LLM-path-only metrics). | `python3 main.py`, `--rescore` | `REPORT_PART1.md` |
| `corpus/<doc_id>.json` | The pipeline run over the **full unlabeled** raw corpus: one file per report or per ASPM row (28 files, 79 findings). Processed, **not scored**. This is also the **findings snapshot** that the agent's findings tools read (`src/mcp_server/store.py`) and that the Docker image copies. | `python3 main.py --corpus` / `--corpus-only` | the agent and the service (Parts 3-4) |
| `corpus_summary.json` | Totals of that corpus run (texts processed, % valid JSON, failed, total findings). | `--corpus` / `--corpus-only` | `REPORT_PART1.md` |
| `observability/` | Part 4 Steps 4 and 5: saved logs, traces and `/metrics` from real runs of the service (not Part 1 output). See `observability/README.md`. | `scripts/observability_demo.py` + `docker compose cp` | `REPORT_PART4.md` |

Run logs (`results/*.log`) are gitignored; the files above are committed on purpose (the course requires model outputs in the repo).

## How to regenerate

```bash
python3 main.py                          # full grid: PAID for Gemini, slow for Ollama; rewrites raw/, metrics.json, REPORT_DATA.json
python3 main.py --models ollama --prompts v1 --sampling deterministic     # one cell
python3 main.py --rescore                # FREE: recompute metrics.json / REPORT_DATA.json from raw/ (e.g. after a scorer change)
python3 main.py --corpus-only            # the unlabeled corpus only (also refreshes the findings snapshot the agent reads)
```

Careful:
- **`make clean` deletes `raw/`, `metrics.json` and `REPORT_DATA.json`** (the Part 1 evidence). It does not touch `corpus/`.
- **Changing `corpus/` changes the agent.** The findings snapshot has a hash that goes into the service's cache key and the Part 3 eval
  results (`snapshot_hash`), and the Part 3 and Part 4 numbers were measured on this exact snapshot (79 findings).
- Never hand-edit a result file. If a number is wrong, fix the cause and re-run (or `--rescore`).

## Where the results of the other parts are

| Question | Folder | Made by | Part |
|---|---|---|---|
| How good is extraction (precision, recall, per model and prompt)? | `results/` (here), table in `REPORT_PART1.md` | `python3 main.py` | 1 |
| How good is retrieval? Is the RAG answer correct, cited, grounded? | `evals/results/retrieval_metrics.json`, `evals/results/eval_metrics.json`; the frozen reference is `evals/baseline.json` | `python3 main.py --eval-retrieval`, `--evals [--judge] [--gate]` | 2 |
| What was ingested? | `data/rag/ingest_manifest.json`, `ingest_report.json` (committed); `chunks.jsonl` and `embeddings_cache.json` are generated and gitignored | `python3 main.py --ingest` | 2 |
| How good is the agent (35 tasks, N runs, with traces)? | `evals/agent/results/<tag>/` (`summary.json` + `traces/`) | `python3 main.py --agent-evals --tag <tag>` | 3 |
| Same agent suite through the API path (28 tasks) | `evals/api/results/gate_n1`, `gate_n3` (+ `evals/api/failure_analysis.json`) | `python3 -m evals.api.run_gate` | 4 |
| How good are the backup models (Step 5) on the same 28 tasks? | `evals/api/results/lite_gate_n1` (`gemini-3.5-flash-lite`), `ollama_gate_n1` (`qwen3:8b`) | `python3 -m evals.api.run_gate --model ...` | 4 (Step 5) |
| Does the real `flash-lite` tier answer behind an unreachable primary? | `evals/api/results/failover_live/` | `python3 -m evals.api.run_failover_live` | 4 (Step 5) |
| Is Part 2 still green on the Part 4 code? | `evals/api/results/part2_gate/` | `python3 main.py --evals --gate` | 4 |
| How fast and how expensive is the service? | `bench/results/<tag>/` (`meta.json`, `requests.jsonl`, `tables.json`, `tables.md`; saved runs `gemini_1`, `gemini_2`, `ollama_small`; see `bench/README.md`) | `python3 -m bench.run_bench`, `python3 -m bench.report` | 4 |
| What does the service log, and does the alert fire? | `results/observability/<run>/` (`traces.jsonl`, `errors.log`, `metrics_*.json`) | `scripts/observability_demo.py` + `docker compose cp` (see its README) | 4 (Step 4) |
| What happens when the model provider is down (Step 5)? | `results/observability/failover_*/` (`responses.json`, `stream.txt`, `errors.log`, `traces.jsonl`, `metrics_*.json`; `failover_ollama` has its own file set, see its README) | `scripts/observability_demo.py --responses` (see its README) | 4 (Step 5) |
| Do the guardrails (PII, injection, side effects, limits) work? | `evals/api/results/guard_offline`, `guard_live`, `guard_i01_i02`, `guard_corpus_scan.json`, `guard_overhead.json` | `python3 -m evals.api.run_guard`, `run_gate`, `scan_corpus`, `measure_guard` | 4 (Step 3) |
| The reports | `REPORT_PART1.md` … `REPORT_PART4.md` (Parts 3-4 are generated from the folders above) | `scripts/make_report_part3.py`, `scripts/make_report_part4.py` | 3, 4 |

The agent result folders in `evals/agent/results/`, in the order they were made (the full table with pass rates and costs is in
`REPORT_PART3.md`): `first_run` (the first live run; **never overwritten**), `fix1` and `fix2` (after the first fix rounds), `mcp1` (tools over MCP),
`step3_base`, `step3_v3`, `step3_n3`, `step3_fix1`, `step3_final` (the Step 3 runs), **`final_code`** (the final N=3 run: the Part 3 reference
that the API gate is compared with), and `feedback_demo.json` (the before/after feedback demo).

## Runtime files that are not results (gitignored)

| Path | What | Written by |
|---|---|---|
| `outbox/tickets/` | Simulated ticket drafts | the agent's ticket tool (never through the API: there a ticket is only a `pending_action`) |
| `outbox/chats/` | One JSONL chat log per user | `python3 main.py --agent --chat` |
| `data/agent_memory/<user>.json` | Long-term memory (facts and style rules) | the agent CLI; read-only over the API |
| `.models/` | The downloaded embedding model | the first run that embeds text |

## Reading a result file

1. Look at `meta` first: the model, the prompt / system / tools versions, the date, and `git_head`. A `+dirty` suffix means the code, prompts or
   tasks differed from that commit, so the result cannot be reproduced from the commit alone.
2. Then the numbers (`metrics`), then the rows that failed, then the **answers** in the traces. A PASS is not proof.
3. Compare only like with like: the same model, the same task set, the same snapshot (see `tests/README.md`, "How to read the results").
