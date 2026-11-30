# AGENT_LOG — running log of work with the coding agent (Part 3)

Written at the time, not afterwards (HW3 Step 4: concrete episodes, not general
words). Format follows lesson 14's RETRO: when / task / what I asked / what came
out / how much was fixed / conclusion. `REFLECTION.md` is authored by the
maintainer from this log.

**Coding agent:** Kiro CLI. **Model:** `claude-sonnet-5.5` (switched from "Auto" on
2026-11-30 before any code was written, so one model owns this log).
Agent runtime models (separate from the coding agent): Gemini `gemini-3.5-flash`
(graded runs), Ollama `qwen3:8b` (optional, not running at day 1).

---

## 2026-11-30 — Day 1: branches, smoke tests

**Task:** Task 0 + day-1 smoke tests (DEV_HANDOFF3 §2).
**Asked:** read the plan docs, create `part-3-agent`, check the model client works.
**Came out:**
- Branches `part-3-agent` and `feature/part-3-step-1-agent` cut from `origin/master`
  (Part 2 + CI approval gate were already merged: PR #5, #6).
- Installed `openai==3.60.0` and `mcp==2.3.0` in the Python 3.13 venv (both verified on
  PyPI first). `mcp.server.MCPServer` exists, as lesson 12 says.
- **Smoke test, Gemini OpenAI-compat tool calling:** single tool call OK, parallel tool
  calls OK, no-tool turn OK — but the first tool-result turn returned **HTTP 400
  "Function call is missing a thought_signature"**. Gemini 3 puts a signature in
  `tool_call.extra_content.google.thought_signature` and requires it echoed back. The
  lessons (written for OpenRouter) do not do this. **Fix:** `ChatModel` keeps
  `extra_content` verbatim on each tool call. Rule added to `AGENTS.md`.
- Ollama server not running -> optional local profile skipped for now (cut-first item).
- Note: `GEMINI_API_KEY` is in the shell environment, not in `.env` (works, `config.py`
  reads `os.environ`).
**Fixed by hand:** nothing yet.
**Conclusion:** the plan's AD1 ("compat layer, smoke-test first") was right to insist on a
smoke test; the missing-signature failure would otherwise have surfaced mid-loop.

---

## 2026-11-30 — Step 1, part A: foundation (loop, executor, tools, tests)

**Task:** Step 1 foundation: `ChatModel`, limits, loop, executor, 4 read-only tools, descriptors,
system prompt v1, offline tests. (Guard/tickets, fault wrapper, task set and first run are part B.)
**Asked:** "continue with part 3; lesson code is context" — the plan docs and lesson 11 starter were
the spec. Lesson 11 is a starter with TODOs (no solution file), so the loop/executor/limits were
written fresh, following its TODO descriptions.
**Came out:** `src/agent/{config,llm,limits,loop,executor,registry,tools,runtime,cli}.py`,
`src/mcp_server/{models,store}.py`, `prompts/agent/*`, 63 new tests (134 total pass, offline,
0.3 s). Live check with Gemini: parallel tool calls OK, denial for `data` persona explained
without workaround, no-tool greeting uses 0 tools, no-answer question stops after 2 searches.
**What went wrong / fixed by hand:**
- Test bug (mine): the `$` budget test expected a stop but the arithmetic gave $0.04 < $0.05 limit.
  The code was right; the test prices were wrong. Fixed the test, not the code.
- A pytest invocation ran before the test files existed (output "no tests ran" — meaningless);
  re-ran after writing them. A `sed -i` call failed on macOS (BSD sed) -> used the editor tool.
- Design choices that deviate from / refine the plan (flagged, not silent): the repeat limit is
  "executed more than 1 time with the same JSON args" (second identical call ends the run);
  stop reasons added beyond the plan's list: `max_tool_calls`, `model_error`; non-retry-safe
  transient failure -> status `unknown_outcome` (never auto-retried); `search_corpus` has an
  allow-list of source prefixes in code so `data/raw/` can never be reached through it.
**Observed model behaviour (no fix yet):** the answer for CVE-2022-0847 used the name "Dirty Pipe",
which is NOT in the cited corpus document -> rule 1 ("only from search_corpus") was violated on a
trivial question. Logged in `prompts/CHANGELOG.md`; decide on v2 after the first task-set run.
**Spend so far (live Gemini):** four ad-hoc questions + smoke tests, roughly $0.05 in total (from
the traces' token counts at the configured prices, which are still the unverified Part 2 figures).
**Conclusion:** the executor-as-single-choke-point design made the tests easy to write without a
model (every failure path is a record, never an exception). Part B next.
