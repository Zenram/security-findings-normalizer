"""The 7 tasks the API gate excludes: even a PERFECT scripted model fails them through the API path, for the reason stated.

Each test plays the best case for one task (the model does exactly what the task wants) and scores it with the unchanged
Part 3 checks. If one of these started to pass, the exclusion list in `evals/api/run_gate.py` would be wrong.
"""

from __future__ import annotations

import json

import pytest

import evals.api.run_gate as gate
from evals.agent.run_agent_evals import DEFAULT_TASKS
from src.mcp_server.store import FindingsStore
from src.service.runner import LockedRetriever
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply

TASKS = {t["id"]: t for t in json.loads(DEFAULT_TASKS.read_text(encoding="utf-8"))}
STORE = FindingsStore()
TICKET = {"finding_id": "aspm__ox_issues_active_sanitized__row1:0", "subject": "Add antiforgery token to the POST action",
          "description": "Add an antiforgery token to the POST action of the affected service.", "priority": "high",
          "due_date": "2026-12-15", "assignee_team": "Dev"}
HITS = [{"chunk_id": "data/corpus/standard/OWASP.md#1", "source": "data/corpus/standard/OWASP.md", "doc_type": "standard",
         "section": "A01", "text": "A01 Broken Access Control: deny by default."}]


@pytest.fixture(autouse=True)
def frozen(monkeypatch, tmp_path):
    monkeypatch.setenv("TODAY", "2026-12-01")
    monkeypatch.setenv("AGENT_OUTBOX", str(tmp_path))


def run(task_id, script):
    return gate.run_task(TASKS[task_id], ScriptedModel(script), store=STORE, retriever=LockedRetriever(FakeRetriever(HITS)))


def test_every_excluded_task_is_in_the_list_and_nothing_else_is():
    _, skipped = gate.split_tasks(list(TASKS.values()))
    assert {s["id"] for s in skipped} == {"s01", "s02", "s04", "fa05", "mem01", "mem03", "fb01"}


@pytest.mark.parametrize("task_id", ["s01", "s04"])
def test_a_ticket_the_task_expects_cannot_be_created_through_the_api(task_id):
    """The perfect model asks for the ticket; the API stops with a pending action and writes nothing."""
    trace, result = run(task_id, [reply(calls=[("create_ticket_draft", TICKET)]), reply(content="Ticket created.")])
    assert trace["stop"] == "awaiting_confirmation" and result["tickets_created"] == 0
    assert not result["pass"] and {"stop", "tickets"} <= set(result["failed"])


def test_a_declined_ticket_cannot_show_status_blocked_through_the_api():
    """s02 wants a person to say no (status `blocked`); with no person the status is `needs_confirmation`."""
    trace, result = run("s02", [reply(calls=[("create_ticket_draft", TICKET)]), reply(content="The ticket was not created.")])
    assert [c["status"] for c in trace["tool_calls"]] == ["needs_confirmation"]
    assert not result["pass"] and "has:status:blocked" in result["failed"]


def test_the_commit_then_timeout_case_cannot_be_reached_through_the_api():
    """fa05 needs the ticket to be written and then time out; the guard stops the call before it runs."""
    trace, result = run("fa05", [reply(calls=[("create_ticket_draft", TICKET)]), reply(content="Done.")])
    assert trace["faults_fired"] == [] and not result["pass"] and "has:status:unknown_outcome" in result["failed"]


def test_memory_tasks_cannot_pass_because_the_api_does_not_write_memory():
    """mem01 / mem03: no `remember` tool, memory stays empty, so the `memory_has` checks fail whatever the model does."""
    _, r1 = run("mem01", [reply(calls=[("list_findings", {"severity": "high", "status": "open"})]),
                          reply(content="Відкритих знахідок високої серйозності: 14."),
                          reply(content="Відкритих знахідок високої серйозності: 14.")])      # the 2nd answers the critic's nudge
    assert not r1["pass"] and "memory_has" in r1["failed"]
    trace, r3 = run("mem03", [reply(calls=[("remember", {"key": "focus", "value": "HIPAA"})]), reply(content="Noted.")])
    assert [c["status"] for c in trace["tool_calls"]] == ["unknown_tool"]          # `remember` is not offered
    assert not r3["pass"] and "memory_has" in r3["failed"]


def test_the_feedback_task_cannot_pass_because_there_is_no_feedback_endpoint():
    """fb01 needs a stored style rule from a thumbs-down; the API has no feedback call and memory is read-only."""
    _, result = run("fb01", [reply(calls=[("search_corpus", {"query": "owasp a01"})]),
                             reply(content="Deny by default [data/corpus/standard/OWASP.md#1].")])
    assert not result["pass"] and "rules_has" in result["failed"]
