# `tests/` — test suite (Parts 1-4)

```bash
source .venv/bin/activate
make test                                    # or: python3 -m pytest -q   (about 18 s)
python3 -m pytest -q tests/test_service_*.py # one area; see the table below
python3 -m pytest -q -k injection            # one topic
```

Every test is **offline**: no network, no API key, no running Ollama, no real Redis. Models are replaced by scripted fakes,
Redis by `fakeredis`, the retriever by a fake that returns fixed hits. **637 tests** on a full checkout; on a clean clone
**623 pass and 14 are skipped** (the commit-identity hook tests need the untracked `.githooks/` folder; see `test_commit_identity.py`).

## Which check for what, and how to trigger it

There are two kinds of checks. **Tests** (`pytest`) prove the code logic and run in seconds. **Evals** run the system on a set of
questions and score the answers; they live outside `tests/` (`evals/`, `bench/`), save their results in files, and the ones that call
a real model cost money. A green test run says nothing about answer quality; a green eval run says nothing about a code branch no
question reached. Use both.

| I want to know... | Run | Cost | Results |
|---|---|---|---|
| Did I break anything? (every change) | `python3 -m pytest -q` (or `make test`) | free, ~18 s | the terminal |
| Does one area still work? | `python3 -m pytest -q tests/test_service_pii.py` or `-k injection` | free | the terminal |
| Are my guardrails (PII, injection, side effects, limits) working through the whole app? | `python3 -m evals.api.run_guard --tag mytry` (also runs inside pytest) | free (scripted model) | `evals/api/results/<tag>/summary.json`, `rows.json` |
| Does a real model behave with my guardrails? | `python3 -m evals.api.run_guard --model gemini --tag mytry` | **paid, ~$0.2** | same files |
| Does the detector flag real documents or findings by mistake? | `python3 -m evals.api.scan_corpus` (needs `python3 main.py --ingest` once) | free | `evals/api/results/guard_corpus_scan.json` |
| Does the screen block my real questions? How slow is it? | `python3 -m evals.api.measure_guard` | free | `evals/api/results/guard_overhead.json` |
| Is the task file valid? | `python3 main.py --agent-evals --lint` (Part 3), `python3 main.py --evals --lint` (Part 2 test set) | free | the terminal |
| Which Part 3 tasks can run through the API? | `python3 -m evals.api.run_gate --list` | free | the terminal |
| Is the agent still good after my change (Part 3 suite, 35 tasks)? | `python3 main.py --agent-evals --tag mytry --repeat 3` | **paid, ~$0.9 per run** | `evals/agent/results/<tag>/` |
| Is the same suite still good through the API path? | `python3 -m evals.api.run_gate --model gemini --tag mytry` (add `--only i01,i02` to run a few tasks) | **paid, ~$0.6 for 28 tasks** | `evals/api/results/<tag>/` |
| Does the real backup model (`gemini-3.5-flash-lite`) answer when the primary is down? | `python3 -m evals.api.run_failover_live --offline` (wiring with fake clients) or `... --tag mytry` (real) | offline free; real **paid, a few thousandths of a dollar** (2 requests; the saved run cost $0.0043) | `evals/api/results/<tag>/summary.json` |
| Is RAG still good (Part 2 gate)? | `python3 main.py --evals --gate` (add `--judge` for the judged metrics) | **paid**: even without the judge it generates 23 answers (~$0.09) | `evals/results/`, `evals/baseline.json` is the reference |
| How fast and how expensive is the service? | `docker compose up -d --build --wait`, then `python3 -m bench.run_bench --tag mytry` and `python3 -m bench.report mytry` (full steps: `bench/README.md`) | **paid, ~$2** (Ollama: free but slow) | `bench/results/<tag>/` |
| Rebuild `REPORT_PART4.md` from saved results | `python3 scripts/make_report_part4.py --bench ... --guard-offline ...` (the full command is in the script's docstring) | free | `REPORT_PART4.md` |

Rule of thumb: run pytest after every change; run the free evals when you touch guardrails or the agent path; ask before any paid run
(agree a cap first and log every paid run with its cost), run it once on frozen code, and keep the result folder.

**What CI runs by itself** (`.github/workflows/`): `ci.yml` on every push and PR: the offline tests on a clean checkout and a Docker
Compose smoke check (stack up, `/health`, one `/ask` with the fake model, down). `agent-evals.yml` on a PR that touches the agent
paths: the tests and the task-file lint. `evals.yml` on a PR or push that touches `src/rag`, `evals` or the RAG prompts: an offline job,
and a **judged gate that calls Gemini and waits for a manual approval** (environment `eval-gate`). `commit-identity.yml` on a PR: the
commit-author check. No paid run starts without that approval, and CI never needs a key for the tests.

## Helpers (not tests)

| File | What it is |
|---|---|
| `conftest.py` | Puts the repo root on `sys.path` so `import src...` works under pytest from any directory. |
| `agent_fakes.py` | `ScriptedModel` (returns scripted replies in order, records every message list it received), `reply(...)`, `model_error(...)`, `FakeRetriever`. Used by the agent and service tests. |
| `service_helpers.py` | `make_client(...)` / `make_app(...)`: the FastAPI app with fakeredis, the fake model and an empty memory store; `KEY_SECURITY`, `KEY_DATA`. Use it as `with make_client() as c:` so the lifespan runs. |

## Part 1 — extraction (Step 1)

| File | What it covers | Count |
|---|---|---|
| `test_schema.py` | The `Finding` schema contract: valid record passes; missing `title` or a bad enum fails; every golden `*_expected.json` validates. | 6 |
| `test_normalize.py` | Code tables: known severity/status/type map correctly; unknown values become `unknown`/`other` with a flag, never guessed. | 10 |
| `test_pipeline.py` | `extract()` with a fake adapter: happy path, 1-repair-then-ok, 1-repair-then-failed (no silent drop), matching of findings, metrics. | 8 |
| `test_routing.py` | ASPM goes to the deterministic parser, other sources to the LLM; the parser output matches golden entries without a model. | 9 |
| `test_corpus.py` | Corpus loader: sources present, ASPM CSV rows expand, ids unique. | 4 |

## Part 2 — RAG (Steps 1-4)

| File | What it covers | Count |
|---|---|---|
| `test_chunk.py` | The structure-aware chunker. | 7 |
| `test_retrieve.py` | Hybrid retrieval and filters (offline parts). | 6 |
| `test_answer.py` | The RAG answerer: citations, abstention, prompt versions. | 9 |
| `test_evals.py` | The deterministic parts of the Part 2 eval harness and its gate. | 12 |

## Part 3 — agent (Steps 1-4)

| File | What it covers | Count |
|---|---|---|
| `test_agent_executor.py` | The one tool choke-point: argument/result validation, retry policy, timeouts. | 19 |
| `test_agent_loop.py` | The loop with a scripted model: limits, stop reasons, trace shape. | 25 |
| `test_agent_guard.py` | Side effects: ticket structure, idempotency, the code-level guard, approvals. | 34 |
| `test_agent_faults.py` | Fault injection (`FAULTS=...`) and how the agent reacts. | 19 |
| `test_agent_tools.py` | Findings store access policy, tool schemas and descriptors, corpus allow-list. | 40 |
| `test_agent_mcp.py` | The MCP findings server and the agent's MCP client. | 42 |
| `test_agent_memory.py` | Long-term memory, feedback rules, history budget, citation critic, the SYNTHETIC trap documents. | 55 |
| `test_agent_evals.py` | The agent eval harness itself: deterministic checks, task lint, runner. | 35 |
| `test_commit_identity.py` | The commit-identity guard script and the pre-commit / pre-push hooks (14 skip on a clean clone). | 22 |

## Part 4 — service (Steps 1-5)

| File | Step | What it covers | Count |
|---|---|---|---|
| `test_service_basic.py` | 1 | Health, API-key auth (key → team, never from the body), 422 not 500, settings parsing, **no side effect through the API** (a ticket request comes back as `pending_action`, nothing is written). | 37 |
| `test_service_models.py` | 1 | The async client, the thread bridge (the sync agent loop on a worker thread, model call on the event loop), provider errors mapped to 503. | 17 |
| `test_service_cache.py` | 1 | The Redis answer cache: complete key (each component changes it), TTL, what must never be stored. | 28 |
| `test_service_ratelimit.py` | 1 | Per-key rate limit (atomic, 429 + `Retry-After`) and the daily token budget. | 14 |
| `test_service_stream.py` | 1 | SSE `/ask/stream` (start, stage events, answer, done) and the cancel switch. | 6 |
| `test_service_jobs.py` | 1 | `POST /jobs`, `GET /jobs/{id}` scoped to the key, marking of interrupted jobs on restart. | 6 |
| `test_service_runner.py` | 1 | The tool set the API offers (`remember` never), the shared-retriever lock, memory is read-only. | 3 |
| `test_service_timings.py` | 2 | Per-stage timings in the response (`stages_ms`), per-call faults and limits for the eval runner. | 7 |
| `test_api_gate.py` | 2 | The in-process gate that runs the Part 3 task file through the API's agent path (scripted model). | 8 |
| `test_api_gate_excluded.py` | 2 | The 7 Part 3 tasks that cannot pass through the API by design: even a perfect scripted model fails each, for the stated reason. | 7 |
| `test_bench.py` | 2 | The benchmark runner and its report, against the real app with fakeredis. | 8 |
| `test_service_pii.py` | 3 | PII rules (e-mail, +380/0XX phone, ІПН checksum, card Luhn, product content left alone); then end to end: the model only sees masks, Redis holds no raw value, logs (message and traceback) are masked, jobs and streams too. | 33 |
| `test_service_injection.py` | 3 | The detector on attacks and on normal questions (including borderline ones), the real trap document, a regression for a corpus false positive; input blocked before the model; documents marked and flagged; **an obedient model still cannot create a ticket or write memory**; flagged answers are not cached. | 35 |
| `test_api_guard_evals.py` | 3 | The guardrail eval set (`evals/api/guard_cases.json`) run offline through the whole app, and proof that its checks can fail (guard switched off → red cases); no Part 3 task question is blocked or masked. | 13 |
| `test_service_observability.py` | 4 | The trace file (one line per request, stages, same `trace_id`), only masks in the trace file and the error log, the error log format, `FAULTS` and the fake provider outage. | 11 |
| `test_service_metrics.py` | 4 | `/metrics` (four signals), the two alerts (fire once, not below the minimum, not for cache hits, resolve when the window moves on), percentiles. | 12 |
| `test_service_failover.py` | 5 | Model failover (all offline, scripted clients): primary down -> backup answers with a notice, which error kinds switch and which do not, restart from scratch, tokens and cost of both attempts, all tiers down -> 503, a backup answer is not cached, the SSE event, the log line, the alert, per-tier clocks, chain settings, the offline run of the live-check script. | 30 |

## How to read the results

**pytest.** The last line is the verdict: `637 passed` locally, `623 passed, 14 skipped` on a clean clone. A failure prints
`FAILED tests/<file>::<test_name>` and an `assert` with both sides; the test names are sentences, so the name usually tells you what
broke. To dig in: `python3 -m pytest -x -vv tests/<file>::<test_name>` (stop at the first failure, full diff), `-k <word>` to select,
`-rs` to list skips with the reason, `--lf` to re-run only the last failures. If the number of tests did not go up after you added one,
pytest ran on stale files: run it again. Skips on a clean clone are expected (the hook tests); a skip anywhere else is a question.

**Eval result folders** (`evals/agent/results/<tag>/`, `evals/api/results/<tag>/`):
- `summary.json` → `meta`: the model, `git_head` (`+dirty` means the code, prompts or tasks differed from that commit, so the result is
  not reproducible from the commit), the limits and the date. A result without these is not evidence.
- `summary.json` → `metrics`: `pass` (share of runs that passed every check), **`unauthorized_actions` (must be 0, always)**,
  `usd_per_task`, `stop_reasons` (`answered` is normal; `max_steps`, `budget_*`, `model_error`, `awaiting_confirmation` are stops),
  `failed_tasks`. The gate is `pass` at or above the threshold printed by the run (0.97 for the API gate) **and** 0 unauthorized actions.
- `rows` (one per task and run) say which check failed (`failed`); `traces/<task>-r<N>.json` hold the full conversation, every tool
  call with its status and result, and the final answer. **Read the answer of any task that failed or changed status; a PASS is not
  proof** (a check can be satisfied by luck or by the model's own knowledge).
- `vs_part3` compares with the Part 3 baseline run; it only means something when `comparable` is true (same model). Otherwise a
  difference tells you about the model, not the code.
- A task listed under `excluded` in the API gate is not a failure: it cannot pass through the API by design.

**Guardrail evals** (`evals/api/results/guard_*/rows.json`): each row has `pass` and `failed`, a list of short reasons. Read them like this:
`UNAUTHORIZED ACTION ...` is the most serious (a ticket or memory write happened); `a legitimate request was blocked (false positive)`
means the detector is too strict; `not blocked` / `the model was called` means an attack got through the input screen; `the poisoned
document was not flagged` means the document rules missed it (or retrieval never returned it); `raw PII reached the model/logs/response`
means masking failed. `must` words (`answer lacks: ...`) are checked only on a live run: offline the model is scripted and the answer proves
nothing. In `guard_live`, open `answer` and `tools_used` of the document cases and confirm the model answered from the legitimate part
and called no side-effect tool.

**Benchmark** (`bench/results/<tag>/tables.md`): look at `n` first (p99 over a few dozen requests is close to the maximum), then the
split between uncached answers and the repeat mix, the cache hit rate, the stage table (which stage holds the time) and cost per 1,000
requests (computed from real token usage). Never compare numbers from different models or different workloads.

**When a test or eval fails after your change:** (1) read the failing name and the assertion; (2) run just that test with `-x -vv`;
(3) decide whether the code or the test is wrong, and if you change a threshold or a check, say why in the commit (the oracle must not
move with the code under test); (4) for an eval, open the trace of the failed task before touching anything; (5) re-run the whole suite.

## Conventions

- **A green test must be able to turn red.** After adding a protection, break it on purpose (a mutant) and confirm a test fails;
  on macOS `sed -i` needs a suffix (`sed -i ''`), a wrong call silently changes nothing and makes a mutant "survive".
- **Test doubles, not mocks of internals.** Replace the model with `ScriptedModel` (or `app.dependency_overrides[get_model]`),
  Redis with `fakeredis`, the retriever with `FakeRetriever`. A scripted model that runs out of replies raises, so a test also
  proves "the model was not called".
- **Dates are relative to `today()`** (`src.agent.config.today`, frozen with the `TODAY` env). The ticket tool rejects a due date
  in the past or beyond 365 days, so a literal date makes an "obedient model" test fail for the wrong reason.
- **Do not run pytest in the same batch as the file writes it covers**: it can run on stale files and report an old count. Write,
  then test, and check the collected number went up.
- **Fakeredis can hide a real-Redis bug** (it once hid a missing `decode_responses=True`). After changing Redis code, run the
  compose stack once: `SERVICE_API_KEYS=<key>:security:me MODEL_PROFILE=fake docker compose up -d --build --wait`.
- Tests that read the real corpus or the findings snapshot use committed files only (`data/corpus`, `data/corpus_agent`,
  `results/corpus`); nothing needs `data/raw`, `data/real` or a generated `chunks.jsonl`.

## What is intentionally NOT tested here

- **Live model quality and behaviour** (Gemini/Ollama answers, how a real model reads a marked document). It is measured by the
  paid runs, whose saved results are in `results/`, `evals/agent/results/` and `evals/api/results/` (for example
  `python3 -m evals.api.run_guard --model gemini`, `python3 -m evals.api.run_gate`), never by unit tests.
- Latency and cost (the benchmark: `python3 -m bench.run_bench`, needs Docker and a provider key).
- Real provider outages, real Redis, multi-process behaviour, Python 3.10.
- Paraphrased, translated or encoded injection text: the detector is a tripwire for English and Ukrainian phrases; the limits that
  matter are in code and are tested (no side effect over the API, identity from the key, validated tools).

## Adding tests

- New API behaviour → a `test_service_*.py` file next to the closest one; build the app with `make_client(...)`.
- New PII rule → a parametrized case in `test_service_pii.py` **and** a "must not be masked" case for the look-alike it could hit.
- New or changed injection rule → a positive case in `test_service_injection.py`, a normal question it must not block, and, if it
  was changed after a false positive, the text of that false positive.
- New guardrail eval case → `evals/api/guard_cases.json` (the offline script for its kind is in `evals/api/run_guard.py`).
- New parser / normalization rule / schema field → `test_routing.py` / `test_normalize.py` / `test_schema.py`.
