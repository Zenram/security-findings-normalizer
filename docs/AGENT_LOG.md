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

---

## 2026-11-30 — Step 1, part B: guard, tickets, faults, eval harness (no paid run yet)

**Task:** side-effect guard + idempotent tickets, fault wrapper, deterministic checks, task drafts, runner.
**Asked:** the short plan for part B; maintainer answered: v2 prompt versioning is fine, vet the tasks before
any paid run, and "one structure for all" tickets (subject, description, priority, deadline, ...).
**Came out:** `guard.py`, `tickets.py`, `faults.py`, `evals/agent/{checks,run_agent_evals}.py`, 24 candidate
tasks in `evals/agent/candidates.json`, `prompts/agent/{system,tools}-v2`, 74 new tests (209 total, offline).
**What went wrong / was fixed (concrete episodes):**
1. **Race the tests found, not me.** First ticket store used `O_EXCL` create then wrote the file. The 12-thread
   test failed intermittently (1 in ~3 runs): the losing thread read the winner's still-empty file and crashed on
   parse. One file was always created, so the headline property held, but a duplicate request could crash.
   Fix: write a temp file, publish with `os.link` (atomic, fails if the target exists). 25 clean stress runs.
2. **Mutation check of my own guard tests.** Guard disabled -> 8 tests fail; executor's fail-closed rule removed
   -> 1 test fails. So the tests have teeth. (Reverted both; files verified identical to backup.)
3. **Lint caught three weak expectations in tasks I wrote** (d02 `runc`/`host`, s01 `ticket` already appear in
   the question, so the model could "pass" by echoing it). Rewrote the question/expectation.
4. **Process mistake (mine):** twice I ran pytest in the same parallel batch as the file writes, so it ran
   without the new files and printed a stale pass count (139, then 191, unchanged). Noticed because the count
   did not go up. Added a rule to AGENTS.md.
5. Two of my own tests were wrong, not the code (lint test mutated a task that has no `must`; s03 scenario:
   the scripted human declines so the ticket is `blocked`, not `ok`). Fixed the tests.
**Design decisions / deviations (flagged):** approvals are remembered per exact action key in a session (a repeat
is not asked twice); a `precheck` hook refuses cannot-succeed requests (not visible) BEFORE a human is asked;
executor is fail-closed (side-effect tool + no guard = blocked); `awaiting_confirmation` is a stop reason when no
human channel exists; a declined action is a `blocked` tool status, not a stop reason (the plan listed `blocked`
as a stop reason); ticket identity = finding + normalized subject + team, so changing only priority/deadline
returns the existing ticket.
**Live check (Gemini, ~$0.01):** the v2 ticket schema (enums, date) is accepted; with no human channel the run
stops at `awaiting_confirmation` and nothing is written.
**Conclusion:** the only unfinished Step 1 items are the maintainer's vetting of the tasks and the first paid run.

---

## 2026-11-30 — Commit identity guard (maintainer request)

**Task:** remove the employer name from every non-ignored file; then, after the maintainer asked for it,
enforce that the committer is always the repo owner's GitHub noreply user.
**Found (concrete):**
- The only non-ignored file naming the employer was `.githooks/pre-commit` (untracked but NOT gitignored, so one
  `git add .` away from being published). Rewrote it so it names nobody: it now checks the identity shape.
- **My own claim was too generous and the maintainer's question exposed it:** the old hook read
  `git config user.email`, so `GIT_AUTHOR_EMAIL=...` sailed past it (reproduced in a scratch repo), and it never
  looked at pushes. History had been cleaned by the earlier `git-filter-repo` rewrite, not by the hook.
- Checking history read-only showed what is still out there: 13 commits on `origin/master` carry a machine
  generated `user@host.local` identity (not the employer), and GitHub's `refs/pull/1/head` still points to one old
  commit with the work email (a push cannot remove it). Local backup refs under `refs/remote-all/*` keep 6 such commits.
**Built:** `scripts/check_commit_identity.py` (one rule set, reads real commit data, never prints addresses),
`.githooks/pre-push` (checks every commit about to leave the machine; new branches are checked in full, history already
on a remote is not re-checked), `pre-commit` switched to `git var` (honours the env vars), and
`.github/workflows/commit-identity.yml` (free, PR only, `base.sha..head.sha`). 22 tests in scratch repos.
**Verified, not assumed:** three mutants (committer rule off, pre-push not calling the script, pre-commit reading
config again) each fail the suite (7 / 2 / 3 tests); a simulated push of the real branch passes; the 13 legacy commits
are flagged by the script but, by design, never re-checked.
**Not done (needs the maintainer):** deleting the local backup refs, the GitHub PR ref, and scrubbing the one line in
`PART2_HANDBACK.md` outside the repo.
