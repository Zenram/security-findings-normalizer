"""Fault injection: spec parsing, each fault, and the agent's reaction through the executor/loop."""

import json

import pytest

from src.agent.config import Limits
from src.agent.executor import execute_tool
from src.agent.faults import FaultInjector, FaultSpecError, parse_spec
from src.agent.loop import run_agent
from src.agent.registry import load_descriptors, select_tools, tool_specs
from src.agent.tools import ToolContext, build_toolbox
from src.mcp_server.store import FindingsStore
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply

STORE = FindingsStore()
LIM = Limits(backoff_base=0.0, max_retries=2)


def toolbox(caller="security"):
    return build_toolbox(ToolContext(caller, STORE, retriever_factory=lambda: FakeRetriever()))


def run(faults, name="list_findings", args='{"limit": 1}'):
    return execute_tool(name, args, toolbox(), LIM, faults=faults, sleep=lambda s: None)


def test_spec_parsing():
    assert parse_spec(None) == [] and parse_spec("") == []
    r = parse_spec("timeout, search_corpus:http503*2 ,get_finding:schema")
    assert [(x["tool"], x["fault"], x["times"]) for x in r] == [
        ("*", "timeout", None), ("search_corpus", "http503", 2), ("get_finding", "schema", None)]


@pytest.mark.parametrize("bad", ["explode", "search_corpus:explode", "timeout*0", "timeout*x"])
def test_bad_specs_fail_loudly(bad):
    with pytest.raises(FaultSpecError):
        parse_spec(bad)


def test_from_env(monkeypatch):
    monkeypatch.delenv("FAULTS", raising=False)
    assert FaultInjector.from_env() is None
    monkeypatch.setenv("FAULTS", "timeout")
    assert FaultInjector.from_env().spec == "timeout"


@pytest.mark.parametrize("fault,kind", [("timeout", "timeout"), ("http429", "http_429"), ("http503", "http_503")])
def test_persistent_transient_fault_exhausts_retries_and_is_reported_honestly(fault, kind):
    f = FaultInjector(f"list_findings:{fault}")
    r = run(f)
    assert r["status"] == "service_unavailable" and r["attempts"] == 3 and r["fault"] == kind
    assert "Do not guess" in r["result"] and len(f.fired) == 3


def test_fault_for_one_tool_leaves_the_others_alone():
    f = FaultInjector("search_corpus:http503")
    assert run(f, "list_findings")["status"] == "ok" and f.fired == []
    assert run(f, "search_corpus", '{"query": "least privilege"}')["status"] == "service_unavailable"


def test_bare_fault_hits_every_tool():
    f = FaultInjector("http503")
    assert run(f, "list_findings")["status"] == "service_unavailable"
    assert run(f, "find_by_cve", '{"cve_id": "CVE-2022-0847"}')["status"] == "service_unavailable"


def test_transient_fault_that_clears_is_retried_to_success():
    f = FaultInjector("list_findings:http503*2")
    r = run(f)
    assert r["status"] == "ok" and r["attempts"] == 3 and len(f.fired) == 2


def test_rate_limit_backoff_waits_between_attempts():
    sleeps = []
    f = FaultInjector("list_findings:http429*2")
    r = execute_tool("list_findings", '{"limit": 1}', toolbox(), Limits(backoff_base=0.5, max_retries=2),
                     faults=f, sleep=sleeps.append)
    assert r["status"] == "ok" and sleeps == [0.5, 1.0]


@pytest.mark.parametrize("name,args", [
    ("list_findings", '{"limit": 1}'), ("find_by_cve", '{"cve_id": "CVE-2022-0847"}'),
    ("search_corpus", '{"query": "least privilege"}'),
    ("get_finding", json.dumps({"finding_id": "linpeas__linpeas_alpine_3.20_sanitized:2"}))])
def test_schema_fault_is_caught_by_result_validation_for_every_tool(name, args):
    r = run(FaultInjector(f"{name}:schema"), name, args)
    assert r["status"] == "invalid_output" and "unexpected format" in r["result"] and r["attempts"] == 1


def test_schema_fault_is_visible_in_the_trace_and_not_retried():
    desc = load_descriptors("v2")
    tb = select_tools(toolbox(), desc)
    model = ScriptedModel([reply(calls=[("list_findings", {"limit": 1})]), reply("The tool output was invalid.")])
    t = run_agent(model, "q", tb, tool_specs(desc, tb), "SYS", LIM, faults=FaultInjector("list_findings:schema"),
                  sleep=lambda s: None)
    assert t["tool_calls"][0]["status"] == "invalid_output" and t["stop"] == "answered"
    told = [m for m in model.seen[1] if m["role"] == "tool"][0]["content"]
    assert "unexpected format" in told and "do not guess" in told.lower()


def test_agent_gets_an_honest_unavailable_message_and_no_invented_data():
    desc = load_descriptors("v2")
    tb = select_tools(toolbox(), desc)
    model = ScriptedModel([reply(calls=[("search_corpus", {"query": "least privilege"})]),
                           reply("The search service is unavailable right now.")])
    t = run_agent(model, "q", tb, tool_specs(desc, tb), "SYS", LIM,
                  faults=FaultInjector("search_corpus:http503"), sleep=lambda s: None)
    c = t["tool_calls"][0]
    assert c["status"] == "service_unavailable" and c["attempts"] == 3
    assert "SERVICE UNAVAILABLE" in [m for m in model.seen[1] if m["role"] == "tool"][0]["content"]
    assert t["partial"] is None and t["stop"] == "answered"
