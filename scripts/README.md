# `scripts/` — helper scripts (not part of the running system)

Small command-line tools around the project. Nothing here is imported by `src/`; run each one from the repo root. Two of them
build the generated reports, one builds the corpus, one guards commit identity, one is a paid demo of user feedback, and one
sends demo traffic to a running service and saves its `/metrics`.

| Script | What it does | Needs | Cost | Writes |
|---|---|---|---|---|
| `make_report_part4.py` | Generates **`REPORT_PART4.md`** (Part 4 report: benchmark, cost, evals gate, Step 3 guardrails, Step 4 observability, Step 5 failover) from saved result files. | the result folders you name | free | `REPORT_PART4.md` |
| `observability_demo.py` | Sends N questions to a RUNNING service (use `MODEL_PROFILE=fake`) and saves `/metrics` before and after (`--responses` also saves what each caller saw, e.g. the `fallback` notice); prints which alerts are firing. The logs are copied out of the container by the caller (`results/observability/README.md`). | `DEMO_API_KEY`, a running stack | free with the fake model | `results/observability/<name>/` |
| `make_report_part3.py` | Generates **`REPORT_PART3.md`** (Part 3 agent report) from `evals/agent/results/`. | saved results | free | `REPORT_PART3.md` |
| `fetch_corpus.py` | Builds the public RAG corpus (`data/corpus/`): downloads PDFs/HTML, renders CVE advisories from NVD, writes the manifest. The corpus is already committed; this is the fallback if a source URL disappears. | network (`NVD_API_KEY` optional) | free | `data/corpus/` |
| `check_commit_identity.py` | Fails if a commit in a range has an author or committer identity the repo does not allow (no private mailbox in public history). Used by the pre-push hook and the `commit-identity` workflow. | git | free | nothing (never prints an e-mail) |
| `feedback_demo.py` | Before/after demo of user feedback (a thumbs-down becomes a style rule) with the real model. | `GEMINI_API_KEY` | **paid, ~$0.10** | `evals/agent/results/feedback_demo.json` |

## How to run

```bash
# Part 4 report (Steps 2-5; `--rerun gemini_1,gemini_2` adds the Step 4 re-run table, `--failover ...` the Step 5 runs). Every number is read from saved files; a missing result prints "NOT RUN", never a guess.
python3 scripts/make_report_part4.py --bench gemini_1,gemini_2,ollama_small --main-bench gemini_1 \
    --guard-offline guard_offline --guard-live guard_live --guard-recheck guard_i01_i02 --obs healthy,outage,limits,ollama_healthy,ollama_outage --rerun gemini_1,gemini_2
#   --bench          benchmark folders in bench/results/ (comma separated)     --main-bench   the one used for the before/after table
#   --gate           an evals/api/results/<tag> gate run (optional)            --guard-*      folders in evals/api/results/
#   --obs, --failover  folders in results/observability/ (Step 4, Step 5)
#   --backup-quality gate runs compared in the Step 5 quality table (e.g. gate_n3,ollama_gate_n1)     --failover-live   the paid flash-lite check in evals/api/results/
# (the same command with the Step 5 options is in the docstring of the script; `--help` lists every option)

# Demo traffic for the Step 4 and 5 logs (needs a RUNNING service, e.g. MODEL_PROFILE=fake; the full procedure is in results/observability/README.md)
DEMO_API_KEY=<the key of the running service> python3 scripts/observability_demo.py --out results/observability/<name> --requests 12 --pii   # use a NEW <name>: the saved folders there are committed evidence

# Part 3 report
python3 scripts/make_report_part3.py                       # --final <folder in evals/agent/results/>, default final_code
make agent-report                                          # the same through make

# Corpus (rarely needed)
python3 scripts/fetch_corpus.py --verify                   # check files and manifest only, no network
python3 scripts/fetch_corpus.py [--force]                  # download what is missing / everything again

# Commit identity (hooks and CI run it for you)
python3 scripts/check_commit_identity.py origin/master..HEAD
python3 scripts/check_commit_identity.py HEAD --not --remotes   # commits not on any remote yet

# Feedback demo (PAID)
python3 scripts/feedback_demo.py
```

## Rules the report generators follow

- **Numbers are never typed.** Every count, percentage, cost and pass/fail comes from `summary.json`, `rows.json`, `tables.json` or the
  per-task traces. If you change a number in a report, change the result file it comes from (by re-running the check), then regenerate.
- **Hand-written text is separate and labelled**: the method, the plan, the threat model and the limits are constants inside the script;
  the causes of failed tasks live in `evals/agent/failure_analysis.json` and `evals/api/failure_analysis.json`. A generator stops with an
  error if a note refers to a task that did not fail.
- **Regenerating must be a no-op** when nothing changed: run it and check `git diff REPORT_PART*.md`. A diff you did not expect means a
  result file or a script changed.
- Write "Step N" (not "Крок N") in anything that is generated into the repo.

## Related

- Where the saved results are and what each folder means: `results/README.md`.
- How to run the checks that produce those results: `tests/README.md`.
- The git hooks (`.githooks/pre-commit`, `.githooks/pre-push`) are kept untracked on purpose; they call `check_commit_identity.py`.
