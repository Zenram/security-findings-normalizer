# Single-command entry points. Primary entry is `python3 main.py`.

# Uses the project venv when it exists (Python 3.13), otherwise python3 from the active environment.
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

.PHONY: install run test clean ingest eval-retrieval evals evals-ci lint-testset agent agent-chat api-chat mcp-server agent-evals-lint agent-evals agent-report

install:
	$(PYTHON) -m pip install -r requirements.txt

# Full pipeline: extract across model x prompt x sampling, score, write results/.
# Primary command is `python3 main.py`; this target just wraps it.
run:
	$(PYTHON) main.py

# Pass extra args through, e.g.:  make run-args ARGS="--models gemini"
run-args:
	$(PYTHON) main.py $(ARGS)

# --- Part 2 (RAG) ------------------------------------------------------------
ingest:
	$(PYTHON) main.py --ingest

eval-retrieval:
	$(PYTHON) main.py --eval-retrieval

# Deterministic + judged evals (judged needs GEMINI_API_KEY).
evals:
	$(PYTHON) main.py --evals --judge

# CI entry: lint the testset, then deterministic + judged evals with the gate.
evals-ci:
	$(PYTHON) main.py --evals --lint
	$(PYTHON) main.py --evals --judge --gate

lint-testset:
	$(PYTHON) main.py --evals --lint

# --- Part 3 (Agent) ----------------------------------------------------------
# One command (needs GEMINI_API_KEY in .env):   make agent
#   make agent Q="Are we affected by CVE-2022-0847?" TEAM=data     (TEAM = security | data | dev | devops)
#   make agent MCP=1                                              (findings tools served by the MCP server)
# The agent searches the Part 2 index; a fresh clone does not have it (data/rag/chunks.jsonl is generated, free, no key).
data/rag/chunks.jsonl:
	$(PYTHON) main.py --ingest

# Q    the question.
# TEAM whose data the agent may see (the access scope, passed as --as / CALLER_TEAM). Default `security`: sees ALL findings.
#      data | dev | devops see only their own team's findings (security 79, data 28, dev 6, devops 7).
# AGENT_USER  whose long-term MEMORY is used (--user): preferences and feedback rules are kept per name, in
#      data/agent_memory/<username>.json. It has nothing to do with access: memory never changes what TEAM may see.
#      Default `vlad`. (Written AGENT_USER with an underscore: a variable name with a hyphen, agent-user, cannot be
#      passed through the shell or the environment, and USERNAME clashes with the Windows environment variable.)
# MCP  set to 1 to serve the findings tools from the MCP server.
Q ?= Which high severity findings are open?
TEAM ?= security
AGENT_USER ?= vlad
agent: data/rag/chunks.jsonl
	$(PYTHON) main.py --agent "$(Q)" --as $(TEAM) --user $(AGENT_USER) $(if $(MCP),--mcp)

# Conversation with long-term memory and /up /down feedback:  make agent-chat AGENT_USER=anna TEAM=data
agent-chat: data/rag/chunks.jsonl
	$(PYTHON) main.py --agent --chat --as $(TEAM) --user $(AGENT_USER) $(if $(MCP),--mcp)

# Chat over HTTP with the running Part 4 service. Export API_CHAT_TOKEN first.
api-chat:
	@$(PYTHON) -m src.service.cli

# The MCP findings server on its own (stdio), for any MCP client:  make mcp-server TEAM=data
# Client config: mcp.example.json. No key needed.
mcp-server:
	CALLER_TEAM=$(TEAM) $(PYTHON) -m src.mcp_server.findings_server

# Free: validate the 35 agent tasks.
agent-evals-lint:
	$(PYTHON) main.py --agent-evals --lint

# PAID (about $0.9 per run of all 35 tasks): make agent-evals TAG=mytry REPEAT=3
agent-evals:
	$(PYTHON) main.py --agent-evals --tag $(or $(TAG),run) --repeat $(or $(REPEAT),1)

# Free: regenerate REPORT_PART3.md from evals/agent/results/ (FINAL=<results folder>, default final_code).
agent-report:
	$(PYTHON) scripts/make_report_part3.py --final $(or $(FINAL),final_code)

test:
	$(PYTHON) -m pytest -q

clean:
	rm -rf results/raw results/metrics.json results/REPORT_DATA.json __pycache__ .pytest_cache
	touch results/.gitkeep
