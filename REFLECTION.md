# Reflection: Working with a Coding Agent (Part 3, Step 4)

**Coding agent:** Kiro CLI, model `claude-sonnet-5.5`
**Project:** [Security Findings Normalizer](README.md), Part 3 (agent)
**Related documents:** agent report: [`REPORT_PART3.md`](REPORT_PART3.md); how to run: [`QUICKSTART_PART3.md`](QUICKSTART_PART3.md)

## Working Approach

I reviewed every commit and every change the agent made. The coding SDD agent wrote only part of the system: the tools, the MCP server and client, the memory and some of the tests.
I reviewed its traces and results and redirected it where needed.

The five issues below are the points where the agent's first version was wrong and something concrete had to change. Each issue describes the problem, how it was found and how it was fixed.

---

## Issue 1. Race Condition in the Ticket Store, Found by a Test

- **Request:** a ticket tool that never creates a duplicate ticket, even when the same request arrives twice or concurrently (HW3 step 1: side effects and idempotency).
- **Division of work:** I defined the ticket structure, the logic and how tickets are split (idempotency key: finding + normalized subject + team, one file per key). The agent implemented the mechanism afterwards, including a 12-thread test for the "exactly one ticket" property.
- **Problem:** the first store created the file with `O_EXCL` and then wrote into it. The 12-thread test failed in about 1 run in 3: the losing thread read the winner's still-empty file and crashed
  while parsing it. Exactly one file was always created, so the headline property held, but a duplicate request could still crash.
- **Fix:** write a complete temporary file, then publish it with `os.link` (atomic; fails if the target exists). 25 consecutive stress runs passed.
- **Takeaway:** the bug was found by a test written for the property, not because the agent noticed the problem in its own code. Before any commit I run all the required tests and checks, which is why the racy version was never committed.
- **References:**
  - Test `test_concurrent_identical_requests_create_exactly_one_ticket` in [`tests/test_agent_guard.py`](tests/test_agent_guard.py) (commit `71bc9af`)
  - Fixed store: [`src/agent/tickets.py`](src/agent/tickets.py) (commit `6d37b97`; the comment at the `os.link` call explains the `O_EXCL` problem)

## Issue 2. A 25/25 Result That Hid Outside Knowledge

- **Request:** run the task set, fix the failures, and show that the agent uses its tools reliably.
- **What the agent did well:** saved a full trace for every run (tool calls, chunk ids, `finish_reason`). After the first run it diagnosed three real failures from the traces
  (a CVE list making up 97% of a result, an empty reply caused by hidden reasoning tokens, and a task that did not force a limit) and fixed them with measured results. The `fix2` run scored 25/25.
- **Problem:** the 25/25 was not proof of correct behavior. Task `m02` passed only because the model wrote "(Classic Buffer Overflow)", the name of CWE-120, from its own knowledge. That phrase appears in no tool result of the run.
  I found this by comparing the chunk ids in the saved trace with the answer. Root cause: the description chunk of an advisory is never ranked for a CVE-id query. Under the stricter `system-v3` rule the agent
  correctly stated that the documents gave no description, and `m02` failed 3 of 3 runs in `step3_n3`.
- **Fix (in code, not in the task):** `exact_cve_chunks` in [`src/agent/tools.py`](src/agent/tools.py) returns the whole advisory first when a query contains a CVE id (`tools-v5`). The Part 2 retriever is
  unchanged, and a test pins that. After the fix, `m02` and `k01` pass 3 of 3. A new rule was added to `AGENTS.md`: after a green run, read the answers, not only PASS.
- **References:**
  - Results: [`evals/agent/results/fix2/`](evals/agent/results/fix2), [`step3_n3/`](evals/agent/results/step3_n3)
  - Fix commit: `b74a920`
  - Tests: `test_exact_lookup_is_limited_to_cve_advisories_and_to_two_ids` and `test_exact_lookup_does_not_change_the_part_2_retriever` in [`tests/test_agent_memory.py`](tests/test_agent_memory.py)
  - Analysis: [`evals/agent/failure_analysis.json`](evals/agent/failure_analysis.json) (task `m02`); [`REPORT_PART3.md`](REPORT_PART3.md) section 5.1

## Issue 3. A Too-Loose Conflict Check and a Critic Regression

- **Request:** answers must cite real sources (a critic), and when two versions of a policy disagree, the answer must say so and cite both (tasks `c01`, `c02`).
- **What the agent did well:** built the critic, two policy versions with different dates, the conflict tasks and an N=3 report generated from the result files.
- **Problem A: a check that verified nothing.** The first conflict check was satisfied by the string "1.0" in a citation line. All 6 trap tasks passed in `step3_base`. Re-scored with a strict check,
  `c01` and `c02` fail (the old prompt cites both versions but never says "conflict").
  - **Fix:** tightened the check after the results were seen.
  - **Fix:** re-scored the saved results offline instead of editing them.
  - **Result:** this is the one clear measured effect of the `system-v3` prompt.
- **Problem B: a regression introduced by the agent.** The first critic required citations on clarifying questions. As a result, `fa04` used an extra step and exceeded its budget in one run, and the critic produced false positives on `s03`, `b01` and `fa03`.
  - **Fix:** the critic now accepts an answer that names a source id in any form.
  - **Trade-off:** one flaky run in 105 in the run `step3_final` (`m01`, id written in backticks), disclosed in `REPORT_PART3.md` rather than hidden. The critic was not changed afterwards; the later re-run on the final code (`final_code`) passed 105/105, which shows the flake is rare, not that it is fixed.
- **References:**
  - [`src/agent/critic.py`](src/agent/critic.py), [`evals/agent/checks.py`](evals/agent/checks.py) (commits `b74a920`, `6fe9f55`)
  - Results: [`step3_base/`](evals/agent/results/step3_base), [`step3_final/`](evals/agent/results/step3_final) (commit `85e990a`), [`final_code/`](evals/agent/results/final_code)
  - [`REPORT_PART3.md`](REPORT_PART3.md) sections 4, 5.3 and 5.5

## Issue 4. "One Command" and the Variable Names Failed on a Fresh Machine

- **Request:** verify the technical requirements (one command, keys only in `.env`, cost per 1,000 requests), followed by short product-level redirects on the `make` variables (my comments during the session).
- **What the agent did well:** verified each requirement instead of assuming it, using `make -n` and a real fresh clone.
- **Problems found:**
  1. `make agent AS=data` silently ran `--as as`, because `AS` is a built-in make variable (the assembler). The `make -n` output exposed it.
  2. A fresh clone has no `data/rag/chunks.jsonl` (generated and gitignored), so the one-command run would have failed.
  3. `.env.example` lacked the price variables, so the dollar budget could not be enforced on a fresh clone.
  4. The agent's variable names (`WHO`, `ME`) were unclear. I asked "What is the ME parameter?", and it took three renames to reach `TEAM` and `AGENT_USER`.
- **Fix:** `TEAM` (access scope, default `security`) and `AGENT_USER` (memory name, default `vlad`). The Makefile now builds the index on demand and prefers `.venv/bin/python`. A real fresh clone then ran
  `make agent` end to end in about 88 s at a cost of $0.03.
- **References:** [`Makefile`](Makefile), [`.env.example`](.env.example) (commit `b7c0a94`, PR #4); the rule in [`AGENTS.md`](AGENTS.md); README section "Technical requirements".

## Issue 5. A Review Found a Gap in the Human-Approval Guard

- **Request:** a fresh-context review of the safety modules by a separate review agent (`semantic_reviewer`) that had not seen the work. I triaged its findings into fix / ask / leave, and at least one fix had to be proven by a test.
- **What the review agent did well:** it returned 13 candidate findings with reproductions and found no defect in `tickets.py`, the module that had the race in Issue 1. Deciding which findings were real, and what to do with each, was my review.
- **Problem:** the guard remembered an approval under the ticket's idempotency key, which ignores priority and description. After I approved a *low* ticket whose first attempt failed, a retry with *critical* priority and
  different text ran without a second approval prompt. My mutation checks (guard off: 8 tests fail) proved the guard was exercised, but no test covered what an approval actually covers.
- **Fix:** the guard now decides on a key built from every field the person was shown. The new test fails on the old `guard.py` and passes on the new one; the suite grew from 361 to 362 tests.
  My first version also changed a set that the eval checker reads as its oracle for "unauthorized actions", which broke an existing test. I restored it and added a second set instead.
- **Findings not accepted on trust:** I reproduced only this finding myself (a failing test first). The review agent read test names, not full test bodies, and I made no paid run, so nothing is claimed about live-model behaviour. The other 12 findings were sorted like this:

  | Decision | Findings | Reason |
  |---|---|---|
  | **ask** (6) | memory `remember` accepts a substring (`en` inside "open"); the claim filter misses plurals ("all permissions"); MCP start timeout leaks a thread; in `--mcp` mode the ticket precheck bypasses the tool timeout; an exception in the guard's confirm callback escapes `execute_tool`; the critic accepts a cited id that is only a prefix (`#1` vs `#12`) | They change how the live model may behave or touch a path with a live run. `AGENTS.md` requires a paid re-run of `fa04`, `s03`, `b01`, `fa03` before the critic is tightened |
  | **leave** (6) | critic abstain phrases match anywhere; two user names can share one memory file; a wrong-shaped memory file crashes; memory cache across two processes; `remember` marked retry-safe and `/new` does not reset approvals; MCP counter and marker details | Deliberately lenient heuristics (the stricter critic caused the regression in Issue 3), single-user local files, or no safety effect |

- **References:**
  - Test `test_approval_covers_the_content_the_person_saw_not_only_the_ticket_identity` in [`tests/test_agent_guard.py`](tests/test_agent_guard.py)
  - [`src/agent/guard.py`](src/agent/guard.py)
  - Commit: `2e72f70`

---

## How I Verified the Generated Code

| Method | Evidence |
|---|---|
| Offline tests with a scripted fake model (no key, no network); the suite grew from 248 to 290, 361 and now 362 tests | [`tests/`](tests), `tests/agent_fakes.py` |
| **Mutation checks.** Via the agent, I broke its protections one at a time and confirmed that tests failed: guard off (8 fail), fail-closed off (1), result cap off (2), CVE cap off (3), empty-reply retry off (3), MCP denial marker renamed (6), server default identity (1), memory provenance off (3), claim filter off (8), TTL off (1), critic off (3), exact lookup off (2), history budget off (2), identity hooks (3 mutants: 7/2/3). Mutants were applied by hand and reverted; one is kept as a test | `test_deliberate_break_a_guard_that_always_allows_creates_the_unapproved_ticket` in [`tests/test_agent_guard.py`](tests/test_agent_guard.py) |
| A lint of the tasks themselves, which rejected three weak expectations written by the agent (the expected text was already in the question) | `python3 main.py --agent-evals --lint` |
| Deterministic task checks, N=3 runs and a generated report | [`evals/agent/checks.py`](evals/agent/checks.py), [`REPORT_PART3.md`](REPORT_PART3.md) |
| Reading answers and trace ids after a green run; re-scoring saved results instead of editing them | Issues 2 and 3; [`evals/agent/results/`](evals/agent/results) |
| Fresh clone and `make -n` for the technical requirements | Issue 4 |
| A fresh-context review agent proposing findings on a bounded set of modules, which I triaged and reproduced | Issue 5 |
| Every commit proposed to me and approved by me before it was made | the commit history on `part-3-agent` |

### Smaller Agent Mistakes That Became `AGENTS.md` Rules

- Running `pytest` in the same parallel batch as the file writes it was meant to cover, which produced a stale pass count (happened twice).
- Underestimating the cost of one run by a factor of 2.5.
- Renaming `candidates.json` without searching for its references, which left a branch red.
- Proposing to loosen task `s04` instead of fixing the underlying cause.

## Instructions and Configuration the Coding Agent Worked With

| File | Purpose |
|---|---|
| [`AGENTS.md`](AGENTS.md) | Rules added after each agent mistake: token accounting, pytest ordering, commit identity, MCP and memory rules, "a green run is not proof", the `AS` make variable, the checker's oracle |
| [`prompts/CHANGELOG.md`](prompts/CHANGELOG.md), [`prompts/agent/`](prompts/agent) | Prompt and tool-descriptor versions, each with the measured reason for the change; released versions are never edited |
| [`evals/agent/tasks.json`](evals/agent/tasks.json), [`checks.py`](evals/agent/checks.py), [`failure_analysis.json`](evals/agent/failure_analysis.json) | The 35 tasks (each with a `why`), the tightened checks and the causes of failures |
| [`evals/agent/results/`](evals/agent/results), [`REPORT_PART3.md`](REPORT_PART3.md) | Every run, including the protected `first_run` and the fix rounds |
| [`Makefile`](Makefile), [`.env.example`](.env.example), [`mcp.example.json`](mcp.example.json), [`.github/workflows/agent-evals.yml`](.github/workflows/agent-evals.yml) | One-command run, price variables, MCP client configuration and the free CI job |
| [`scripts/check_commit_identity.py`](scripts/check_commit_identity.py), [`tests/test_commit_identity.py`](tests/test_commit_identity.py) | The commit-identity guard (the local `.githooks/` it feeds are not tracked) |
