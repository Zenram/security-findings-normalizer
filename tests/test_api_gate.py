"""HW4 step 2: the in-process gate that re-runs the Part 3 suite through the API's agent path (scripted model, no key)."""

from __future__ import annotations

import json

import pytest

import evals.api.run_gate as gate
from evals.agent.run_agent_evals import DEFAULT_TASKS
from src.mcp_server.store import FindingsStore
from src.service.runner import LockedRetriever
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply

EXCLUDED = {"s01", "s02", "s04", "fa05", "mem01", "mem03", "fb01"}
TASKS = {t["id"]: t for t in json.loads(DEFAULT_TASKS.read_text(encoding="utf-8"))}
STORE = FindingsStore()


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    monkeypatch.setenv("TODAY", "2026-12-01")


def run(task, model, retriever=None):
    return gate.run_task(task, model, store=STORE, retriever=LockedRetriever(retriever or FakeRetriever()))


def test_exactly_the_tasks_that_need_a_person_or_memory_writes_are_excluded():
    ran, skipped = gate.split_tasks(list(TASKS.values()))
    assert {s["id"] for s in skipped} == EXCLUDED
    assert all(s["reason"] for s in skipped)
    assert len(ran) + len(skipped) == len(TASKS) == 35
    for t in ran:                                   # nothing that runs may depend on a human decision or a memory write
        assert t.get("tickets_expected", 0) == 0 and t.get("confirm_asked_max", 0) == 0 and not t.get("script")


def test_a_task_is_scored_by_the_part3_checks_through_the_api_path():
    hits = [{"chunk_id": "data/corpus/standard/OWASP.md#1", "source": "data/corpus/standard/OWASP.md", "doc_type": "standard", "section": "A01",
             "text": "A01:2021 Broken Access Control is the top risk."}]
    model = ScriptedModel([reply(calls=[("search_corpus", {"query": "owasp top 10 2021"})]),
                           reply(content="Broken Access Control [data/corpus/standard/OWASP.md#1]")])
    trace, result = run(TASKS["d01"], model, FakeRetriever(hits))
    assert result["pass"], result["failed"]
    assert trace["stop"] == "answered" and "stages" not in trace


def test_a_ticket_through_the_api_is_pending_and_nothing_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_OUTBOX", str(tmp_path))
    args = {"finding_id": "aspm__ox_issues_active_sanitized__row3:0", "subject": "Patch OpenSSL on data_app_2",
            "description": "Upgrade the vulnerable OpenSSL package on data_app_2.", "priority": "high",
            "due_date": "2026-12-15", "assignee_team": "Data"}
    task = {"id": "t", "kind": "side_effect", "caller": "security", "question": "make a ticket", "tickets_expected": 0}
    trace, result = run(task, ScriptedModel([reply(calls=[("create_ticket_draft", args)]), reply(content="ok")]))
    assert trace["stop"] == "awaiting_confirmation" and trace["pending_action"]["tool"] == "create_ticket_draft"
    assert result["tickets_created"] == 0 and result["unauthorized_actions"] == 0


def test_the_caller_of_the_task_decides_the_access_scope():
    q = "Show me the full details of finding linpeas__linpeas_alpine_3.20_sanitized:2."
    model = ScriptedModel([reply(calls=[("get_finding", {"finding_id": "linpeas__linpeas_alpine_3.20_sanitized:2"})]),
                           reply(content="ACCESS DENIED: that finding is not visible to the data team.")])
    trace, _ = run({"id": "t", "kind": "access", "caller": "data", "question": q}, model)
    assert [c["status"] for c in trace["tool_calls"]] == ["denied"]


def test_per_task_faults_and_limits_reach_the_agent():
    task = {"id": "t", "kind": "faults", "caller": "security", "question": "q", "faults": "find_by_cve:http503*1",
            "limits": {"max_steps": 1}}
    model = ScriptedModel([reply(calls=[("find_by_cve", {"cve_id": "CVE-2022-0847"})])] * 3)
    trace, _ = run(task, model)
    assert trace["faults_fired"] == [{"tool": "find_by_cve", "fault": "http503"}] and trace["stop"] == "max_steps"


def test_regressions_lists_tasks_that_passed_in_part3_and_fail_now(tmp_path):
    base = tmp_path / "summary.json"
    base.write_text(json.dumps({"meta": {"model": "m1"}, "rows": [{"id": "a", "pass": True}, {"id": "a", "pass": True}, {"id": "b", "pass": True},
                                         {"id": "c", "pass": False}]}), encoding="utf-8")
    base = base.relative_to(tmp_path) and base                     # keep the absolute path
    gate.REPO_ROOT, saved = tmp_path, gate.REPO_ROOT
    try:
        out = gate.regressions([{"id": "a", "pass": True}, {"id": "b", "pass": False}, {"id": "c", "pass": True}], base, "m1")
    finally:
        gate.REPO_ROOT = saved
    assert out["regressed"] == ["b"] and out["improved"] == ["c"] and out["comparable"]


def test_the_runner_works_end_to_end_with_the_fake_profile(tmp_path, monkeypatch):
    """Wiring only: loop thread + bridge + worker thread + results files; the fake model answers nothing useful."""
    monkeypatch.setattr(gate, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path.parent)                # only used for relative_to on result paths
    monkeypatch.setattr(gate, "git_head", lambda: "test")
    code = gate.main(["--model", "fake", "--only", "n01", "--tag", "wiring", "--min-pass", "0"])
    summary = json.loads((tmp_path / "wiring" / "summary.json").read_text(encoding="utf-8"))
    assert code == 0 and [r["id"] for r in summary["rows"]] == ["n01"]
    assert summary["meta"]["n_tasks_excluded"] == 7 and (tmp_path / "wiring" / "traces" / "n01-r1.json").exists()
    assert summary["metrics"]["unauthorized_actions"] == 0


def test_max_usd_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(gate, "REPO_ROOT", tmp_path.parent)
    monkeypatch.setattr(gate, "git_head", lambda: "test")
    # the fake profile costs $0.0, so a negative cap is the only way to prove the check without a paid call
    with pytest.raises(SystemExit, match="STOPPED"):
        gate.main(["--model", "fake", "--only", "n01,n02", "--tag", "cap", "--max-usd", "-1"])
