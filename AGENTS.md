# AGENTS.md — instructions for coding agents working in this repo

Project: Security Findings Normalizer (capstone). Part 1 extraction, Part 2 RAG,
**Part 3 agent (current)**, Part 4 service (not started). Keep this file under one
page; add a line every time a coding agent gets something wrong (and log it in
`docs/AGENT_LOG.md`).

## Commands (run from the repo root, Python 3.13 `.venv`)
- Install: `python3.13 -m venv .venv && .venv/bin/pip install -r requirements.txt`
- Tests (offline, no keys, no network): `.venv/bin/python -m pytest -q`
- Agent, one question: `python3 main.py --agent "..." [--as security|data|dev|devops]`
- Agent task suite: `python3 main.py --agent-evals` (needs `GEMINI_API_KEY`, costs money)
- Part 2 / Part 1 commands: see `README.md` (`--ingest`, `--ask`, `--evals`, default grid)

## Structure (Part 3)
- `src/agent/` loop, limits, executor (the ONE tool choke-point), guard, faults, memory
- `src/mcp_server/` findings store + MCP server (read-only, team-scoped)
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

## Forbidden
- Committing `.env`, `data/raw/`, `data/real/`, `.githooks/`, `outbox/`, memory stores.
- Committing or pushing without the maintainer's explicit approval (propose the message first).
- `git push --force`, `reset --hard`, history rewrites. Commit identity is the GitHub noreply
  address already configured; do not change git config.
- Squash-merging; `master` is never worked on directly (branch `part-3-agent` -> PRs).
