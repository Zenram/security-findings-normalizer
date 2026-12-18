# AGENTS.md — instructions for coding agents working in this repo

Security Findings Normalizer covers extraction, retrieval, the agent, and the API
service. Start with the [project README](README.md), [service and data guides](wiki/README.md),
or [final evaluation report](REPORT.md). Keep this file under one page and record coding
agent mistakes here and in `docs/AGENT_LOG.md`.

## Commands (run from the repo root, Python 3.13 `.venv`)
- Install: `python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt`
- Tests (offline, no keys, no network): `.venv/bin/python -m pytest -q`
- Agent, one question: `make agent Q="..." TEAM=data [MCP=1]` or `python3 main.py --agent "..." [--as security|data|dev|devops]`; chat: `make agent-chat`; MCP server alone: `make mcp-server`
  (never name a make variable `AS`: it is the assembler)
- Agent task suite: `python3 main.py --agent-evals` (needs `GEMINI_API_KEY`, costs money)
- Part 2 / Part 1 commands: see `README.md` (`--ingest`, `--ask`, `--evals`, default grid)

## Part 4 service (`src/service/`)
- Run offline: `MODEL_PROFILE=fake uvicorn --factory src.service.app:create_app`; stack: `MODEL_PROFILE=fake docker compose up -d --build --wait`. Claim the first Security RW token once with `docker compose exec -T api python -m src.service.admin claim-bootstrap`.
- `Authorization: Bearer` resolves team, user, and access from SQLite. Credential management is local via `python -m src.service.admin` with Security RW authorization. A ticket request still returns `pending_action` for review.
- The agent loop is sync: it runs in a worker thread (`asyncio.to_thread`), never on the event loop. Tests use `tests/service_helpers.py` (fakeredis + fake model) and `app.dependency_overrides[get_model]`.
- The token registry is in the `auth-state` Compose volume. Preserve it during routine restarts. `/health` is public for readiness. [Token management](wiki/api-token-management.md)
- Benchmark: `python3 -m bench.run_bench` (clears only `ans:*` keys, once per pass) then `python3 -m bench.report <tag>`. API eval gate: `python3 -m evals.api.run_gate --list|--model gemini` (PAID). Some Part 3 tasks cannot pass through the API by design: check `--list` before calling a result a regression.
- macOS `sed -i` needs a suffix argument (`sed -i ''`); a wrong call silently changes nothing. Edit files with the edit tools or Python, and check a mutation test really mutated.
- Guardrails (Step 3): the question is masked ONCE at the gateway (`src/service/screen.py`, `pii.py`) and only the masked text reaches the cache key, the model and the logs; the log-record factory masks every record. `src/service/trace.py` calls `pii.mask()` on every text field (ids are skipped: a 32-hex id can pass Luhn). Injection: `injection.py` blocks the input and marks tool-result text as untrusted; flagged answers are never cached. Evals: `python3 -m evals.api.run_guard` (offline, free, also in pytest) or `--model gemini` (PAID, about $0.2); `python3 -m evals.api.scan_corpus` (false positives on the real corpus).
- Step 4: logs and traces go to `LOG_DIR` (`logs/`, gitignored; compose volume `logs`). Every WARNING/ERROR line is in `errors.log`; alerts log ONE `ALERT ... FIRING` line on the change, not per request. `FAULTS` / `FAKE_MODEL_FAILURE` are tests and demos only (the cache key does not contain them). Demo files for the HW4 check: `results/observability/` (commented ignore line in `.gitignore`).
- Step 5: failover re-runs the request from scratch on the next model tier (`src/service/failover.py`; Gemini `thought_signature` cannot move between models); every tier has its own limits; a fallback answer is never cached and always carries `fallback` in the response. A MEASURED run (eval, benchmark) must not switch models silently: `evals/api/run_guard.py` passes `fallback_tiers=[]`; for a benchmark set `FALLBACK_CHAIN=none` or check `errors.fallback` in `/metrics`. Demo: `results/observability/failover_*`.
- A detector rule changed after seeing a false positive needs a regression test for that text and a sentence in the report (the scan is then measured on the data the fix was made on). A test date must be relative to `today()`, never a literal (the ticket tool rejects dates in the past and beyond 365 days).

## Structure (Part 3)
- `src/agent/` loop, limits, executor (the ONE tool choke-point), guard, faults, memory
- `src/mcp_server/` findings store + MCP server (read-only, team-scoped); `src/agent/mcp_client.py` is its host-side client
- `prompts/agent/` system prompt + tool descriptors, versioned, logged in `prompts/CHANGELOG.md`
- `evals/agent/` task set, deterministic checks, results (`results/first_run/` is never edited)
- `data/corpus_agent/` SYNTHETIC trap docs (injection, two policy versions); label them as such
- `tests/test_agent_*.py` use a scripted fake model; they must never need a key

## Rules
- Side-effect safety lives in CODE (`src/agent/guard.py`), never only in a prompt line.
- Tool descriptions live in `prompts/agent/tools-vN.json`, not in Python. Never edit a
  released version in place: add `vN+1` and a CHANGELOG entry.
- Every tool result is validated by a Pydantic model; failures are visible in the trace,
  never a silent `None`.
- Identity (`caller team`) comes from the session/server environment, NEVER from a tool
  argument or from model/document text.
- Never fabricate: numbers in REPORT files are generated from `evals/agent/results/`,
  not typed by hand. State the unit of every count (files -> docs -> chunks).
- Do not change Part 2 numbers, `evals/baseline.json`, or `src/models/base.py`
  (`ModelAdapter`). The agent uses its own `ChatModel` in `src/agent/llm.py`.
- Gemini 3 tool calls carry a `thought_signature` in `tool_call.extra_content`; it MUST be
  echoed back in the assistant message or the next turn returns HTTP 400.
- Verify a package exists on PyPI before adding it; pin exact versions.
- Never run `pytest` in the same parallel batch as the file writes it is meant to cover: it
  silently runs without them and reports a stale pass count. Write first, then test, and check
  that the number of collected tests went up.
- Run `python3 main.py --agent-evals --lint` after touching `evals/agent/*.json`; a task whose
  `must` text already appears in its question is trivially true and is rejected by the lint.

- Token accounting: Gemini's `completion_tokens` EXCLUDES hidden reasoning tokens but they are billed and spent from
  `max_tokens`. Use `total - prompt` (done in `ChatModel`); never trust a cost number produced before that fix. Always
  save and read `finish_reason` (`length` = the answer was cut off).
- MCP: the server's stdout is the protocol (never `print()` there); identity is the `CALLER_TEAM` env var of the server
  process, never a tool argument; the MCP SDK wraps server errors as `Error executing tool X: ...`, so match the
  `ACCESS DENIED: ` marker anywhere in the text, not at the start. Test with `--mcp` runs only after `pytest` is green.
- Memory (`src/agent/memory.py`): `remember` is accepted only if the value is in the USER'S OWN messages of this session; access or
  identity claims are never stored; identity is always the session's `caller`. Entries expire after 30 days (checked on read).
- A check that a model can satisfy with a version number or a word from its own knowledge is not a check: after a green run, look at the
  answers, not only at PASS (the 25/25 of `fix2` hid an outside-knowledge pass in `m02`).
- Tool results must stay small: lists are capped and the executor refuses results over `max_result_chars`.
- Do not change what a set read by an eval checker means (`Guard.approved_keys` = approved ticket identities): the metric's oracle must not move with the
  code under test. Approvals are decided on `approved_content` (identity + every shown field), not on the idempotency key alone.
- After renaming or moving a file, grep for its old name (tests, docs, workflows) before committing.
- `docs/AGENT_LOG.md` is gitignored (maintainer decision, PR #8): keep writing it, it is local only.

## Forbidden
- Committing `.env`, `data/raw/`, `data/real/`, `.githooks/`, `outbox/`, memory stores.
- Committing or pushing without the maintainer's explicit approval (propose the message first).
- `git push --force`, `reset --hard`, history rewrites. Do not change git config.
- Commit identity: the COMMITTER must be exactly `37214410+Zenram@users.noreply.github.com`;
  the author must be a `...@users.noreply.github.com` address. Never export `GIT_AUTHOR_EMAIL` /
  `GIT_COMMITTER_EMAIL`. Enforced three times: `.githooks/pre-commit` (local, uses `git var`),
  `.githooks/pre-push` (local, reads the real commits) and the `commit-identity` CI workflow on
  every PR, all through `scripts/check_commit_identity.py`. Do not print email addresses in output.
- Squash-merging; `master` is never worked on directly (branch `part-3-agent` -> PRs).
