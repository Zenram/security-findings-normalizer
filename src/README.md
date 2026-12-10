# `src/` — implementation map (Parts 1-4)

One package, four layers. Each layer was added on top of the previous one and wraps it instead of rewriting it:

```
Part 4  service/      FastAPI: auth, rate limit, cache, SSE, jobs, PII mask, injection screen, trace, metrics, model failover   (HTTP in, JSON out)
           │ runs, in a worker thread, ONE request through
Part 3  agent/        tool-calling loop with hard limits, one tool choke-point, side-effect guard, memory
           │ calls its tools                                      │ reads findings through
Part 2  rag/          ingest → chunk → embed → hybrid retrieve → cited answer      mcp_server/ (read-only, team-scoped store)
                                                                                    │ over the committed snapshot results/corpus/
Part 1  extract / parsers / models / normalize / evaluate: raw reports → validated findings (the snapshot above)
```

| Folder / file | Part | What it is | Docs |
|---|---|---|---|
| `config.py`, `models/`, `parsers/`, `routing.py`, `prompts.py`, `extract.py`, `validate.py`, `normalize.py`, `evaluate.py`, `cost.py`, `golden.py`, `corpus.py`, `runner.py`, `main.py` | 1 | Structured extraction and its measurement (the table below). | this file |
| `rag/` | 2 | Retrieval-augmented answering over the public corpus, with sources and honest refusal. | `rag/README.md`, `evals/README.md` |
| `agent/` | 3 | The agent: loop, limits, executor, guard, faults, memory, critic, tools, MCP client. | `REPORT_PART3.md`, `QUICKSTART_PART3.md`, `AGENTS.md` |
| `mcp_server/` | 3 | The findings gateway: a read-only, team-scoped store and an MCP server over it. | `REPORT_PART3.md` |
| `service/` | 4 | The agent as an HTTP service plus the guardrails, observability and model failover. | `QUICKSTART_PART4.md`, `REPORT_PART4.md`, `AGENTS.md` |

Dependency rule: a layer may import the ones below it, never above (`agent/` does not import `service/`, `rag/` does not import
`agent/`). Part 1-3 code is **wrapped, not changed** by Part 4; the Part 2 numbers (`evals/baseline.json`) and `models/base.py` stay frozen.

## Part 1 — extraction files

```
raw text ─► routing.detect_source ─► PARSER path (aspm)   ─┐
                                 └─► LLM path (everything) ─┤
                                                            ▼
            prompts.render ─► models/* (Gemini|Ollama) ─► validate.parse
            ─► normalize (code table assigns enums) ─► schema-validate
            ─► 1 repair if invalid, else "failed" ─► evaluate vs golden
```

| File | Responsibility |
|---|---|
| `config.py` | All configuration: env/`.env` loading, model ids (`GEMINI_MODEL`, `OLLAMA_MODEL`), `SamplingConfig` (deterministic vs sampled), `RunConfig` (the model × prompt × sampling grid), timeouts, pacing, price vars. |
| `routing.py` | **D1 routing.** `detect_source(text)` classifies a doc (aspm / team_report / linpeas / mixed / unknown); `route_and_extract(...)` sends structured ASPM to the parser and everything else to the LLM. Stamps `route`/`source` on each result. |
| `parsers/aspm_parser.py` | Deterministic Ox ASPM parser (CSV + golden block format). Maps columns → schema fields, applies D4 dual-severity + D6 team inference + CVE extraction. **No model call.** |
| `prompts.py` | Loads versioned prompt files (`prompts/extract_vN.md`) and injects the source text into the `{source_text}` data-boundary. |
| `models/base.py` | The shared `ModelAdapter` contract + `ModelResponse` dataclass. Adapters only return raw text + timing + token usage; parsing/validation happens upstream. |
| `models/gemini_adapter.py` | Gemini (cloud) adapter via `google-genai`. Structured-output request, timeout, and quota-aware retry (parses the server's `retryDelay` on 429/503). |
| `models/ollama_adapter.py` | Ollama (local) adapter via REST. `format:"json"` + `think:false` (so reasoning models like qwen3 return the answer fast). |
| `models/__init__.py` | `get_adapter(model_id)` registry ("gemini" / "ollama"). |
| `extract.py` | The shared `extract(text, model, prompt_version, sampling) -> ExtractionResult` interface. Owns the **1-repair-then-fail** loop and the per-result metadata log (model, prompt version, sampling, latency, tokens, route). |
| `validate.py` | `parse_json_array` (tolerant JSON parsing), `apply_normalization` (runs the D4 tables), `validate_findings` (parse → normalize → schema-validate against `Finding`). |
| `normalize.py` | **D4 code tables.** `normalize_severity` / `normalize_status` / `normalize_finding_type`: map the model's `*_raw` wording to the controlled enums. Unknown → `unknown`/`other` + a flag, never invented. |
| `golden.py` | Loads the `NN_input` / `NN_expected.json` pairs from `data/golden/`. |
| `corpus.py` | Loads the full **unlabeled** raw corpus (team reports + LinPEAS + Ox ASPM rows) for `--corpus` mode. One text per report/LinPEAS file; one text per ASPM CSV **row**. Processed, not scored. |
| `evaluate.py` | **D2 scoring.** `match_findings` (match predicted↔golden by stable key → matched/missed/spurious, never by position), field accuracy over matched pairs, finding-level P/R, % valid JSON, hallucination rate, latency p50/p95. `RunMetrics` aggregates per grid cell. |
| `cost.py` | Cost-per-1000-docs. Provider: real token counts × real prices from `.env` (null if unset — never fabricated). Local: null on purpose (no per-token invoice), reports latency instead. |
| `runner.py` | Ties it together. Sweeps the grid over the golden set, routes each doc, scores (both all-docs and **LLM-path-only**, excluding parser docs — audit A5), writes `results/raw/*.json`, `results/metrics.json`, `results/REPORT_DATA.json`, prints a summary. Flags: `--models/--prompts/--sampling`; `--corpus` / `--corpus-only`; `--rescore` (recompute metrics from existing `results/raw/` without calling models — e.g. after a scorer change). |
| `main.py` | Module entry (`python -m src.main`). The primary entry point is `main.py` at the repo root (`python3 main.py`). |
| `__init__.py` | Package markers (required for imports). |

## Part 2 — `rag/`

Full table with the scope and the design choices: **`rag/README.md`**. In short: `ingest.py` (sources → clean chunks + manifest),
`chunk.py` (structure-aware chunker), `embed.py` (local ONNX embeddings, query cache in `data/rag/embeddings_cache.json`), `index.py`
(Qdrant index), `retrieve.py` (hybrid: dense vectors + BM25 fused with RRF, `doc_type` filter), `answer.py` (cited answer, context budget, "I don't know"),
`ask.py` (CLI), `eval_retrieval.py`, `check_ingest.py`. Generated data goes to `data/rag/` (`chunks.jsonl` is gitignored: run
`python3 main.py --ingest`).

## Part 3 — `agent/` and `mcp_server/`

| File | Responsibility |
|---|---|
| `agent/loop.py` | The loop: model → tool calls → results → model … → answer. Never raises for model/tool problems; returns a JSON-serialisable trace with exactly one stop reason. |
| `agent/runtime.py` | Assembles one `Session` (caller team, tools, prompt versions, guard, memory) and `Session.ask()`. Holds the default prompt versions (system v3, tools v5). |
| `agent/executor.py` | **The one place a tool call is executed**: argument validation, precheck, guard, timeout, retry for retry-safe tools, result validation and size cap. |
| `agent/guard.py` | The side-effect guard, in code, between the model and the tool. With no confirmation channel (the API) a side effect comes back as `needs_confirmation`. |
| `agent/tools.py` | The tools: `search_corpus`, `list_findings`, `get_finding`, `find_by_cve`, `create_ticket_draft`, `remember`; each with Pydantic args/results. |
| `agent/limits.py`, `agent/config.py` | Stop rules (steps, tool calls, tokens, dollars, seconds, repeats) and their env-configurable values. |
| `agent/llm.py` | `ChatModel`: multi-turn chat with tool calling over the OpenAI-compatible endpoint (Gemini, Ollama); token and cost accounting. |
| `agent/faults.py` | Deterministic failure injection (`FAULTS=search_corpus:timeout,...`) at the executor choke-point. |
| `agent/memory.py`, `agent/context.py` | Long-term memory (facts and style rules per user, 30-day expiry) and the short-term history budget. |
| `agent/critic.py`, `agent/citations.py` | The citation check on the final answer before the user sees it. |
| `agent/registry.py` | Loads the versioned prompt files and turns tool descriptors into API tool specs (`prompts/agent/`). |
| `agent/tickets.py` | Simulated ticket drafts, the agent's one side effect (idempotency key, outbox folder). |
| `agent/corpus_agent.py` | The SYNTHETIC trap documents (injection, two policy versions) indexed for the agent only. |
| `agent/mcp_client.py`, `agent/cli.py` | The host-side MCP client; the command line (`python3 main.py --agent "..."`, `--chat`). |
| `mcp_server/store.py` | Read-only, team-scoped store over `results/corpus/*.json` (79 findings). Access policy lives here. |
| `mcp_server/models.py`, `mcp_server/findings_server.py` | Tool argument/result models; the MCP server (stdio) over the store. |

## Part 4 — `service/`

| File | Responsibility |
|---|---|
| `app.py` | `create_app()`: lifespan (async model client, Redis, store, retriever, memory), `/health`, `/ask`, `/ask/stream` (SSE), `/jobs`, `/jobs/{id}`, `/metrics`. Test seams: `redis_factory`, `model_client`, `retriever`, `memory`. |
| `settings.py`, `deps.py` | Env → `Settings` and the API-key table (`key:team:user`); FastAPI dependencies (`get_principal` → 401, `get_model`). Identity comes from the key, never from the body. |
| `schemas.py` | Request/response models (`AskRequest` with `extra=forbid`, `AskResponse` with `stages_ms`, `pii_masked`, `guard_flags`). |
| `runner.py` | Runs one request through the unchanged agent in a worker thread; the API tool set (no `remember`); the locked shared retriever; wraps tools with SSE events and the untrusted-document screen. |
| `models.py` | The async OpenAI-compatible client, the offline fake client, and the thread **bridge** (sync loop ↔ async client on the event loop). |
| `cache.py` | The Redis answer cache: complete key, TTL, `cacheable()` decides what may be stored. |
| `ratelimit.py` | Per-key request rate limit and daily token budget (atomic, `429` + `Retry-After`). |
| `jobs.py` | Background jobs in Redis (`202` + job id, status scoped to the key, restart marking). |
| `trace.py` | Step 4: one masked JSON line per request in `logs/traces.jsonl` (`trace_id`, stages, model calls, tools, tokens, cost); every text field goes through `pii.mask()`. |
| `metrics.py` | Step 4: in-process counters for `GET /metrics` (latency, traffic, errors, saturation), the two alerts (`provider_errors_high`, `budget_near_limit`) and the pure-ASGI middleware that counts every HTTP request. |
| `failover.py` | Step 5: when the primary model's provider fails (timeout, 5xx, 429) re-runs the request FROM SCRATCH on the next tier (`gemini-lite`, then Ollama); each attempt has its own limits; tokens and cost of all attempts are summed; every tier failed = the usual 503. `models.py` builds the tiers (`Tier`, `build_fallbacks`). |
| `logsetup.py` | Step 4: the `logs/errors.log` handler (WARNING and ERROR, `[date time] LEVEL logger: text`). |
| `screen.py`, `pii.py`, `injection.py` | The input screen (Step 3): mask PII once at the gateway, block injection in the question, mark untrusted text in tool results; the log-masking record factory; in-process guard counters. |

**Order of checks for `/ask`, `/ask/stream`, `/jobs`:** key (401) → body (422) → rate limit (429) → daily budget (429) → input screen
(PII masked; an attack is answered with `stop=blocked_input`, no model call) → cache → agent (tool results scanned and marked) → tokens
added to the budget → a clean answer is cached; every outcome (also a 429, a block, a 503) is counted, logged and traced (Step 4). Redis down → 503. Details and the reasons: the docstring of `app.py`, `REPORT_PART4.md`.

## Where the key decisions live

The labels D1-D6 are the numbered design decisions of Part 1 (the scoring, normalization, granularity and team-inference rules are written out in `data/golden/README.md`).

- **D1 routing** → `routing.py` + `parsers/`
- **D2 scoring** → `evaluate.py`
- **D3 injection defense** → the data-boundary in `prompts/extract_v*.md` (tested by golden entry 10)
- **D4 normalization** → `normalize.py` (enums are code-assigned, model only extracts `*_raw`)
- **D5 granularity / D6 team inference** → encoded in the prompts and in `parsers/aspm_parser.py`
- **Side effects** → `agent/guard.py` (code, not prompt); over the API there is no confirmation channel (`service/runner.py`)
- **Identity / access scope** → the API key table (`service/settings.py`) and `mcp_server/store.py`; never a tool argument or text
- **Limits** → `agent/limits.py` + `agent/config.py`, passed to every request by `service/app.py`
- **Trace, metrics, alerts, error log (Step 4)** → `service/trace.py`, `service/metrics.py`, `service/logsetup.py`; wired in `service/app.py` (`observe`, `refuse`)
- **Failover (Step 5)** → `service/failover.py` (switch rules, restart, totals), `service/models.py` (`Tier`, `build_fallbacks`), `service/settings.py` (`FALLBACK_CHAIN`, `limits_for`); wired in `service/app.py` (`answer`); a fallback answer is refused by `cache.cacheable`
- **PII and injection (Step 3)** → `service/pii.py`, `service/injection.py`, `service/screen.py`
- **Cache rules** → `service/cache.py` (key parts and `cacheable()`)
- **Prompts and tool descriptors** → `prompts/` (versioned, see `prompts/README.md`), not Python

## Extending

- **New structured source** (e.g. Trivy): add a parser under `parsers/`, teach `routing.detect_source` to recognize it, and route it to the parser.
- **New finding category / enum value**: add to `schema/finding.py` and the alias map in `normalize.py`.
- **New extraction prompt version**: add `prompts/extract_v4.md`, log it in `prompts/CHANGELOG.md`, add `"v4"` to `RunConfig.prompt_versions`.
- **New agent tool**: a function + Pydantic args/result in `agent/tools.py`, a descriptor in a NEW `prompts/agent/tools-vN.json`, a changelog entry;
  every call already goes through `executor.py`. To offer it over the API add it to `service/runner.API_TOOLS` (and think about the cache and the guard).
- **New API endpoint or check**: `service/app.py`, with the check order above kept; a test in `tests/test_service_*.py` (see `tests/README.md`).
- **New injection or PII rule**: `service/injection.py` / `service/pii.py` with a positive case, a look-alike that must not match, and the corpus scan
  (`python3 -m evals.api.scan_corpus`).
