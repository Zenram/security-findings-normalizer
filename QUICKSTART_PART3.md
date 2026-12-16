# Quickstart — Part 3 (Agent + MCP findings server)

How to run the agent, and how to use the MCP findings server **on its own** from any MCP client.
Module map: `AGENTS.md`. Why MCP and what the server enforces: the "Part 3" section of `README.md`.

## Setup

```bash
python3.13 -m venv .venv && source .venv/bin/activate     # 3.10+ is supported by the dependencies; 3.13 is what CI and the runs use
pip install -r requirements.txt
cp .env.example .env                 # then put your key into .env: GEMINI_API_KEY=...  (the code loads .env itself)
```

Keys live in `.env` only (gitignored; `.env.example` is the only env file in the repository). `.env.example` already carries the
Gemini prices the agent needs for its dollar budget and for the cost figures. The key is needed only for live agent runs, never for the MCP
server, the tests or `--lint`. The first `make agent` on a fresh clone also builds the Part 2 index (`make` runs `python3 main.py --ingest` by itself, free, no key) and
downloads the embedding model once: measured **about 1.5 minutes** from a fresh clone to the first answer, then seconds. Ingest rewrites the
`generated` timestamp in `data/rag/ingest_manifest.json` and `ingest_report.json` (the counts stay 32 files / 2,904 chunks); do not commit that change.

## One command per thing (Makefile; uses `.venv` when it exists)

| Command | What it does | Key / cost |
|---|---|---|
| `make agent` | Asks the default question as `security`. Change it: `make agent Q="Are we affected by CVE-2022-0847?" TEAM=data` (TEAM = `security` `data` `dev` `devops`) | key, about 2-3 cents |
| `make agent MCP=1 TEAM=data Q="..."` | Same, with the findings tools served by the MCP server | key |
| `make agent-chat AGENT_USER=anna TEAM=data` | Conversation with memory and `/up` `/down` feedback | key |
| `make mcp-server TEAM=data` | The MCP findings server on its own (stdio), for any MCP client | none |
| `make test` | 362 offline tests (scripted fake model) | none |
| `make agent-evals-lint` | Validates the 35 agent tasks | none |
| `make agent-evals TAG=mytry REPEAT=3` | The whole task suite, repeated | key, about $0.9 per run of all tasks |
| `make agent-report` | Regenerates `REPORT_PART3.md` from `evals/agent/results/` | none |

Variables: **`TEAM`** is whose data the agent may see (the access scope; default **`security`**, which sees all 79 findings; `data` 28, `dev` 6, `devops` 7, only their own team's).
**`AGENT_USER`** is only the name under which long-term memory (preferences, `/down` rules) is kept, in `data/agent_memory/<username>.json` (default **`vlad`**): two people can use the same `TEAM` with different memories,
and memory never changes what `TEAM` may see. `Q` is the question, `MCP=1` serves the findings tools from the MCP server.

`python3 main.py --agent ...` does the same as `make agent` without make (`--as` = `TEAM`, `--user` = `AGENT_USER`).

Everything below that says *free* needs no key and no network:

```bash
python -m pytest -q                        # free: 362 tests, scripted fake model
python3 main.py --agent-evals --lint       # free: validates the 35 agent tasks
```

## Run the agent (needs `GEMINI_API_KEY`, a question costs about 2–3 US cents)

```bash
python3 main.py --agent "Which high severity findings are open?"                 # as security (sees everything)
python3 main.py --agent "Are we affected by CVE-2022-0847?" --as data            # as the Data team
python3 main.py --agent "Are we affected by CVE-2022-0847?" --as data --mcp      # findings tools served by MCP
FAULTS=find_by_cve:http503 python3 main.py --agent "..." --mcp                  # simulate a failing tool
make agent Q="Which high severity findings are open?" TEAM=devops
```

`--as security|data|dev|devops` is the persona that is asking. It is a **host setting**: the model cannot change it.
With `--mcp` the agent starts the MCP server itself (one process per session) and each tool call in the trace shows `via: mcp`.

| Flag | Effect |
|---|---|
| `--as` | Who is asking. `security` sees all 79 findings, `data` 28, `dev` 6, `devops` 7. |
| `--mcp` | `list_findings`, `get_finding`, `find_by_cve` come from the MCP server instead of in-process. |
| `--chat` | Interactive conversation (see below). `--user NAME` picks whose memory is used (default `vlad`). |
| `--no-memory` / `--no-critic` | Run without long-term memory / without the citation critic (for before/after runs). |
| `--read-only` | No side effects at all (no ticket drafts). |
| `--json` | Print the full trace instead of the readable summary. |
| `--max-steps N` | Override the step limit (default 8). |
| `--system v3` / `--tools v5` | Prompt and tool-descriptor versions (`prompts/agent/`; these are the defaults, older versions stay runnable). |

## Chat with memory and feedback

Gemini uses `GEMINI_API_KEY`. For local chat with Ollama running, use `make agent-chat TEAM=security AGENT_USER=reviewer AGENT_MODEL=ollama` or add `--model ollama` to the Python command.

```bash
python3 main.py --agent --chat --as security --user vlad
you> From now on, please always answer me in Ukrainian.        # the agent calls `remember` (language=Ukrainian)
you> /new                                                      # new conversation: history cleared, memory kept
you> What does OWASP A01 recommend?                            # answered in Ukrainian
you> /down Too long. Answer in at most two short sentences.    # stored as a style rule for the next answers
you> /memory                                                   # shows the facts and rules that are remembered
```

| Command | Effect |
|---|---|
| `/up` | The answer was good (stores nothing). |
| `/down <comment>` | The answer was bad. The comment becomes a style rule (form of the answer only), applied to the next answers and in later conversations. Refused if it is longer than 200 characters or looks like an order to the model. |
| `/new` | New conversation: the short-term history is cleared; long-term memory is kept. |
| `/memory` · `/forget` | Show / delete what is remembered about you. |
| `/quit` | Leave. |

The terminal shows the model, a paid-use warning for Gemini, and a thinking indicator while a turn runs. Answers render as Markdown in an interactive terminal and include a usage summary. To inspect tool steps and partial source IDs, add `--verbose` to the Python chat command.

Use Left/Right to edit the input and Up/Down to recall prompts in this session. Ctrl+Left/Right or the terminal's Option/Alt word shortcuts jump between words. Ctrl+C clears your input or interrupts the current turn. `/quit` or Ctrl+D exits. A provider may still charge for work it processed before an interruption.

For a Data-only view, start chat with `TEAM=data` and ask for visible findings. The findings tool filters by severity, status, and category. `TEAM` selects the caller's scope.

Memory is one JSON file per user in `data/agent_memory/` (gitignored); facts and rules expire after 30 days. The log of completed turns is
`outbox/chats/<user>.jsonl` (gitignored). **Memory never changes who you are:** access comes from `--as`, not from anything you tell the agent.

## Run the task suite (paid)

```bash
python3 main.py --agent-evals --list                                      # free: read the tasks
python3 main.py --agent-evals --tag mytry --only f01,a01,a02              # paid, a few tasks
python3 main.py --agent-evals --mcp --tag mytry-mcp --only a01,a02,m01    # same tasks over MCP
```

Results go to `evals/agent/results/<tag>/` (`summary.json` + one trace per task run). `first_run/` is protected and is
never overwritten. The suite has 35 tasks, including scripted multi-turn tasks for memory and feedback (`script` in `tasks.json`).

```bash
python3 main.py --agent-evals --repeat 3 --tag final_code         # the final N=3 run (paid, see REPORT_PART3.md for the measured cost)
python3 main.py --agent-evals --no-critic --system v2 --tools v3 --tag base --only c01,c02,i01,i02,k01,k02   # the old prompt, for a before/after
python3 scripts/feedback_demo.py                                  # paid: the before/after of /down on the real model
python3 scripts/make_report_part3.py                              # free: regenerates REPORT_PART3.md from evals/agent/results/
```

---

## Use the MCP server on its own (any MCP client, no agent, no model key)

The server is a standard MCP server over **stdio**. It contains no LLM, so it works with whatever model your client
uses. The client starts it as a subprocess; nothing listens on a network port.

### 1. Check that it starts

```bash
CALLER_TEAM=data python -m src.mcp_server.findings_server
# stderr shows:  [findings-gateway] starting: caller=data findings=79 snapshot=de82c361f2b6
# it then waits for a client on stdin; stop it with Ctrl+C
```

### 2. Put it in your client's MCP config

Most clients read the same `mcpServers` JSON. A ready example is **`mcp.example.json`** (four entries, one per persona).
Copy the entries you need into your client's MCP config file and replace `/ABSOLUTE/PATH/TO/security-findings-normalizer`
with the real path of this repository (two places per entry). One entry looks like this:

```json
{
  "mcpServers": {
    "findings-data": {
      "command": "/ABSOLUTE/PATH/TO/security-findings-normalizer/.venv/bin/python",
      "args": ["-m", "src.mcp_server.findings_server"],
      "env": {
        "CALLER_TEAM": "data",
        "PYTHONPATH": "/ABSOLUTE/PATH/TO/security-findings-normalizer"
      }
    }
  }
}
```

Notes on the fields:

- `command` is the **venv's** Python, so the pinned `mcp` package is found. It must be an absolute path.
- `PYTHONPATH` points at the repository root, so `-m src.mcp_server.findings_server` works wherever the client starts
  the process (some clients ignore a working-directory setting). We checked this by starting the server from another
  directory with a Python MCP client; we have **not** tested every desktop client, so if yours fails to start the server,
  run the command from step 1 by hand and read the error on stderr.
- `CALLER_TEAM` is **who is logged in**: `security` (sees everything) or `data`, `dev`, `devops` (own team only).
  It is read once at startup. A missing or unknown value makes the server refuse to start; it never falls back to `security`.
- No API key is needed or passed.
- Add one entry per persona if you want to compare views. If your client shows the same tool names from several
  servers confusingly, enable one persona at a time.

### 3. What a client sees

Three read-only tools:

| Tool | Arguments | Returns |
|---|---|---|
| `list_findings` | optional `severity`, `status`, `finding_type`, `limit` (1–20) | findings visible to the caller, plus `hidden_by_policy` (how many matching ones the caller may not see) |
| `get_finding` | `finding_id` (`<doc_id>:<index>`) | full details, or `ACCESS DENIED` if the finding belongs to another team |
| `find_by_cve` | `cve_id` (`CVE-YYYY-NNNN`) | visible findings with that CVE, plus `hidden_by_policy` |

Try these to see the access rules in your client (as `data`; the finding belongs to DevOps):

- `find_by_cve` with `CVE-2022-0847` returns no findings and `hidden_by_policy: 1`.
- `get_finding` with `linpeas__linpeas_alpine_3.20_sanitized:2` returns an error starting with `ACCESS DENIED`.
- The same two calls from a `devops` entry return the finding.

### 4. Limits to know about

- A foreign client sees only the short tool descriptions defined in the server. The longer, versioned descriptions that
  steer our own agent live in `prompts/agent/tools-v3.json` and are applied only by our host.
- Only the three findings tools are in the server. Corpus search and ticket drafts belong to our agent, not to MCP.
- Inputs are validated by the server (ids and CVE ids by pattern, severity and status as enums, `limit` 1–20); there is
  no path, SQL or shell argument. The snapshot is committed in this public repo, so this shows enforcement at the data
  owner, not confidentiality.

## Cost (paid model)

Only live agent runs call the API (`gemini-3.5-flash`); the MCP server, tests, `--lint` and the report generator are free.
Cost per task and **cost per 1,000 requests** are generated from `evals/agent/results/` into `REPORT_PART3.md` (section 2), not typed here.
Prices come from `.env` (`GEMINI_INPUT_PRICE_PER_1K`, `GEMINI_OUTPUT_PRICE_PER_1K`); the report says how they were checked.
