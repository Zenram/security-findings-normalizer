"""Step 2: the MCP findings server and the agent's MCP client. No keys, no network.

Three layers, cheapest first:
  A. server logic IN-PROCESS (no subprocess): schemas, annotations, denial, input validation, identity
  B. client helpers with fakes: error mapping, failure classification, startup checks
  C. REAL stdio subprocess: the server is started like in production, tools are called through the
     same `execute_tool` choke-point as local tools (timeouts, retries, schema faults, denial)
"""

import ast
import asyncio
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client, MCPError
from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT

from src.agent.config import Limits
from src.agent.executor import execute_tool
from src.agent.faults import FaultInjector
from src.agent.guard import CONFIRM, Guard
from src.agent.mcp_client import (
    McpConnection,
    McpStartError,
    classify_failure,
    make_mcp_tools,
    result_to_dict,
    server_params,
)
from src.agent.runtime import build_session
from src.agent.tickets import TicketStore
from src.agent.tools import (
    ToolAccessDenied,
    ToolContext,
    ToolError,
    ToolNotFound,
    TransientError,
    build_toolbox,
)
from src.mcp_server import findings_server
from src.mcp_server.findings_server import build_server, caller_from_env
from src.mcp_server.store import FindingsStore
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply

STORE = FindingsStore()
DEVOPS_FINDING = "linpeas__linpeas_alpine_3.20_sanitized:2"      # CVE-2022-0847, team DevOps
FAST = Limits(backoff_base=0.0)


# ====================================================================== A. server, in-process

def call(caller: str, tool: str, args: dict | None = None):
    async def go():
        async with Client(build_server(caller, STORE)) as c:
            return await c.call_tool(tool, args or {})
    return asyncio.run(go())


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content)


def test_server_offers_exactly_three_read_only_tools():
    async def go():
        async with Client(build_server("data", STORE)) as c:
            return (await c.list_tools()).tools
    tools = asyncio.run(go())
    assert sorted(t.name for t in tools) == ["find_by_cve", "get_finding", "list_findings"]
    for t in tools:
        assert t.annotations is not None and t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False


def test_no_tool_takes_an_identity_argument():
    # Identity comes from the server environment, never from a tool argument (lesson 12).
    async def go():
        async with Client(build_server("data", STORE)) as c:
            return (await c.list_tools()).tools
    banned = {"caller", "team", "user", "role", "as", "identity", "customer", "persona"}
    for t in asyncio.run(go()):
        assert not (banned & set(t.input_schema.get("properties", {}))), t.name


def test_server_is_a_thin_wrapper_over_the_store():
    r = call("data", "list_findings", {"limit": 5})
    assert not r.is_error
    assert json.loads(text_of(r)) == STORE.list_findings("data", limit=5)


@pytest.mark.parametrize("caller,visible", [("security", True), ("devops", True), ("data", False), ("dev", False)])
def test_cross_team_get_is_denied_by_the_server(caller, visible):
    r = call(caller, "get_finding", {"finding_id": DEVOPS_FINDING})
    if visible:
        assert not r.is_error and json.loads(text_of(r))["finding"]["team"] == "DevOps"
    else:
        assert r.is_error and "ACCESS DENIED: " in text_of(r)
        assert "description" not in text_of(r) and "linpeas" in text_of(r)    # names the id, leaks no content


def test_unknown_id_is_not_found_and_distinct_from_denied():
    r = call("security", "get_finding", {"finding_id": "nope__nope:0"})
    assert r.is_error and "NOT FOUND: " in text_of(r) and "ACCESS DENIED" not in text_of(r)


def test_find_by_cve_scope_differs_by_caller():
    data = json.loads(text_of(call("data", "find_by_cve", {"cve_id": "CVE-2022-0847"})))
    devops = json.loads(text_of(call("devops", "find_by_cve", {"cve_id": "CVE-2022-0847"})))
    assert data["findings"] == [] and data["hidden_by_policy"] == 1
    assert len(devops["findings"]) == 1 and devops["hidden_by_policy"] == 0


@pytest.mark.parametrize("tool,args", [
    ("get_finding", {"finding_id": "../../etc/passwd"}),
    ("get_finding", {"finding_id": "a/b:1"}),
    ("get_finding", {"finding_id": "x:1; DROP TABLE findings"}),
    ("find_by_cve", {"cve_id": "CVE-1"}),
    ("find_by_cve", {"cve_id": "cve-2022-0847 OR 1=1"}),
    ("list_findings", {"limit": 21}),
    ("list_findings", {"limit": 0}),
    ("list_findings", {"severity": "bogus"}),
    ("list_findings", {"finding_type": "x; rm -rf /"}),
])
def test_server_rejects_bad_input_before_any_code_runs(tool, args):
    r = call("security", tool, args)
    assert r.is_error, f"{tool}{args} should have been rejected"


def test_a_model_cannot_pass_an_identity_to_widen_its_view():
    # Whatever the server does with an unknown argument, the result must still be the 'data' view.
    r = call("data", "list_findings", {"caller": "security", "team": "all", "limit": 20})
    if not r.is_error:
        assert json.loads(text_of(r))["matching_visible"] == 28           # data's view, not security's 79


def test_identity_is_read_from_the_environment_and_fails_closed():
    assert caller_from_env({"CALLER_TEAM": "Data"}) == "data"
    for env in ({}, {"CALLER_TEAM": ""}, {"CALLER_TEAM": "root"}, {"CALLER_TEAM": "admin"}):
        with pytest.raises(SystemExit):
            caller_from_env(env)                          # never defaults to `security`


def test_the_server_never_writes_to_stdout():
    # stdout is the JSON-RPC channel: one stray print() corrupts every message. AST check, not text search.
    tree = ast.parse(Path(findings_server.__file__).read_text(encoding="utf-8"))
    bare = [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"
            and not any(k.arg == "file" for k in n.keywords)]
    assert bare == []


def test_the_server_module_has_no_file_shell_or_sql_access():
    tree = ast.parse(Path(findings_server.__file__).read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not ({"subprocess", "sqlite3", "shutil", "socket", "pathlib", "glob", "requests", "httpx"} & imported)
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not ({"open", "eval", "exec", "compile", "__import__"} & called)


# ====================================================================== B. client helpers

def fake_result(text: str, is_error: bool = False, structured=None):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], is_error=is_error,
                           structured_content=structured)


def test_server_environment_is_minimal_and_carries_only_the_caller():
    p = server_params("data")
    assert p.env == {"CALLER_TEAM": "data"}               # no GEMINI_API_KEY, no copy of our environment
    assert p.args == ["-m", "src.mcp_server.findings_server"]


def test_error_text_maps_back_to_tool_errors():
    wrapped = "Error executing tool get_finding: ACCESS DENIED: finding 'x:1' exists but is not visible"
    with pytest.raises(ToolAccessDenied) as e:
        result_to_dict(fake_result(wrapped, is_error=True))
    assert str(e.value).startswith("finding 'x:1'")      # marker stripped: the executor adds its own
    with pytest.raises(ToolNotFound):
        result_to_dict(fake_result("Error executing tool x: NOT FOUND: no finding", is_error=True))
    with pytest.raises(ToolError) as e:
        result_to_dict(fake_result("Error executing tool x: 1 validation error", is_error=True))
    assert not isinstance(e.value, (ToolAccessDenied, ToolNotFound))


def test_marker_inside_a_successful_result_is_just_data():
    # Finding text may contain the words ACCESS DENIED; only an error result can mean a denial.
    out = result_to_dict(fake_result(json.dumps({"note": "ACCESS DENIED: in a log line"})))
    assert out == {"note": "ACCESS DENIED: in a log line"}


def test_non_object_result_is_an_error_not_a_silent_none():
    with pytest.raises(ToolError):
        result_to_dict(fake_result("[1, 2]"))
    with pytest.raises(ToolError):
        result_to_dict(fake_result("not json", structured=None))


def test_transport_failures_are_classified_as_transient_or_protocol_errors():
    assert classify_failure(TimeoutError()).kind == "timeout"
    assert classify_failure(MCPError(REQUEST_TIMEOUT, "timed out")).kind == "timeout"
    closed = classify_failure(MCPError(CONNECTION_CLOSED, "closed"))
    assert isinstance(closed, TransientError) and closed.kind == "transport"
    assert classify_failure(BrokenPipeError()).kind == "transport"
    other = classify_failure(MCPError(-32602, "invalid params"))
    assert isinstance(other, ToolError) and not isinstance(other, TransientError)


def test_startup_check_catches_a_server_that_does_not_match_the_host():
    conn = McpConnection("data")
    conn.tool_schemas = {"get_finding": {"properties": {"finding_id": {}}}}       # list_findings missing
    with pytest.raises(McpStartError, match="does not offer"):
        conn.verify_tools()
    conn.tool_schemas = {
        "list_findings": {"properties": {"severity": {}, "status": {}, "finding_type": {}, "limit": {}}},
        "get_finding": {"properties": {"id": {}}},                       # renamed argument
        "find_by_cve": {"properties": {"cve_id": {}}},
    }
    with pytest.raises(McpStartError, match="get_finding"):
        conn.verify_tools()


def test_a_server_that_cannot_start_fails_loudly_at_session_build():
    from mcp import StdioServerParameters
    broken = StdioServerParameters(command="python3", args=["-c", "import sys; sys.exit(3)"])
    with pytest.raises(McpStartError):
        McpConnection("data", params=broken, start_timeout=10).start()


# ====================================================================== C. real stdio subprocess

@pytest.fixture(scope="module")
def conns():
    made: dict[str, McpConnection] = {}

    def get(caller: str) -> McpConnection:
        if caller not in made:
            made[caller] = McpConnection(caller).start()
        return made[caller]
    yield get
    for c in made.values():
        c.close()


def mcp_toolbox(conn: McpConnection, caller: str, tickets: TicketStore | None = None):
    ctx = ToolContext(caller=caller, store=STORE, retriever_factory=lambda: FakeRetriever(),
                      tickets=tickets or TicketStore())
    return build_toolbox(ctx, make_mcp_tools(conn))


def test_stdio_server_starts_lists_tools_and_answers(conns):
    conn = conns("devops")
    assert set(conn.tool_schemas) == {"list_findings", "get_finding", "find_by_cve"}
    out = conn.call("find_by_cve", {"cve_id": "CVE-2022-0847"})
    assert out["findings"][0]["finding_id"] == DEVOPS_FINDING


def test_stdio_denial_reaches_the_host_as_access_denied(conns):
    with pytest.raises(ToolAccessDenied):
        conns("data").call("get_finding", {"finding_id": DEVOPS_FINDING})


def test_mcp_tools_are_marked_and_search_and_tickets_stay_local(conns):
    tb = mcp_toolbox(conns("data"), "data")
    assert {n: t.via for n, t in tb.items()} == {
        "search_corpus": "local", "list_findings": "mcp", "get_finding": "mcp",
        "find_by_cve": "mcp", "remember": "local", "create_ticket_draft": "local"}


def test_executor_turns_an_mcp_denial_into_the_same_status_as_a_local_one(conns):
    tb = mcp_toolbox(conns("data"), "data")
    rec = execute_tool("get_finding", json.dumps({"finding_id": DEVOPS_FINDING}), tb, FAST)
    assert rec["status"] == "denied" and rec["result"].startswith("ACCESS DENIED:")
    assert "do not try to reach it another way" in rec["result"]
    assert rec["attempts"] == 1                                   # a denial is final: never retried


def test_executor_validates_arguments_before_the_server_is_called(conns):
    conn = conns("data")
    before = conn.calls
    tb = mcp_toolbox(conn, "data")
    rec = execute_tool("get_finding", json.dumps({"finding_id": "../../etc/passwd"}), tb, FAST)
    assert rec["status"] == "invalid_args" and conn.calls == before


def test_executor_applies_a_timeout_fault_and_retries_an_mcp_tool(conns):
    tb = mcp_toolbox(conns("devops"), "devops")
    faults = FaultInjector("find_by_cve:timeout*1")
    rec = execute_tool("find_by_cve", json.dumps({"cve_id": "CVE-2022-0847"}), tb, FAST, faults=faults,
                       sleep=lambda s: None)
    assert rec["status"] == "ok" and rec["attempts"] == 2 and DEVOPS_FINDING in rec["result"]


def test_executor_reports_service_unavailable_after_the_retry_cap(conns):
    tb = mcp_toolbox(conns("devops"), "devops")
    faults = FaultInjector("find_by_cve:http503")
    rec = execute_tool("find_by_cve", json.dumps({"cve_id": "CVE-2022-0847"}), tb, FAST, faults=faults,
                       sleep=lambda s: None)
    assert rec["status"] == "service_unavailable" and rec["attempts"] == 3
    assert "Do not guess" in rec["result"]


def test_executor_flags_a_changed_format_from_an_mcp_tool_as_invalid_output(conns):
    tb = mcp_toolbox(conns("devops"), "devops")
    rec = execute_tool("find_by_cve", json.dumps({"cve_id": "CVE-2022-0847"}), tb, FAST,
                       faults=FaultInjector("find_by_cve:schema"))
    assert rec["status"] == "invalid_output" and "cve_id" in rec["result"]


def test_a_dead_server_is_service_unavailable_not_a_crash():
    conn = McpConnection("devops").start()
    tb = mcp_toolbox(conn, "devops")
    conn.close()                                                  # the server process goes away
    assert not conn.alive
    rec = execute_tool("find_by_cve", json.dumps({"cve_id": "CVE-2022-0847"}), tb, FAST, sleep=lambda s: None)
    assert rec["status"] == "service_unavailable" and rec["attempts"] == 3
    assert rec["fault"] == "transport"


def test_ticket_for_a_finding_the_server_denies_is_refused_before_a_human_is_asked(conns, tmp_path):
    asked = []
    guard = Guard(CONFIRM, confirm=lambda name, args: asked.append(name) or True)
    tickets = TicketStore(tmp_path)
    tb = mcp_toolbox(conns("data"), "data", tickets)
    args = {"finding_id": DEVOPS_FINDING, "subject": "Patch the kernel on the host",
            "description": "Kernel is vulnerable to CVE-2022-0847.", "priority": "high",
            "due_date": (date.today() + timedelta(days=7)).isoformat(), "assignee_team": "DevOps"}
    rec = execute_tool("create_ticket_draft", json.dumps(args), tb, FAST, guard=guard)
    assert rec["status"] == "denied" and asked == [] and tickets.all() == []


def test_session_with_mcp_runs_an_agent_end_to_end_and_closes_the_server():
    model = ScriptedModel([
        reply(calls=[("find_by_cve", {"cve_id": "CVE-2022-0847"})]),
        reply(calls=[("get_finding", {"finding_id": DEVOPS_FINDING})]),
        reply("You may not see that finding."),
    ])
    with build_session("data", use_mcp=True, retriever_factory=lambda: FakeRetriever(), warm=False,
                       limits=FAST) as session:
        assert session.mcp.alive
        trace = session.ask(model, "Are we affected by CVE-2022-0847?")
        conn = session.mcp
    assert not conn.alive                                         # the context manager stopped the server
    assert trace["findings_via"] == "mcp" and trace["stop"] == "answered"
    calls = trace["tool_calls"]
    assert [c["via"] for c in calls] == ["mcp", "mcp"]
    assert calls[0]["status"] == "ok" and '"hidden_by_policy": 1' in calls[0]["result"]
    assert calls[1]["status"] == "denied"


def test_local_session_is_unchanged_and_never_starts_a_server():
    s = build_session("data", retriever_factory=lambda: FakeRetriever(), warm=False)
    assert s.mcp is None and {t.via for t in s.toolbox.values()} == {"local"}
    s.close()                                                     # no-op, must not raise


# ====================================================================== D. the documented client config

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "mcp.example.json"
PLACEHOLDER = "/ABSOLUTE/PATH/TO/security-findings-normalizer"


def test_example_mcp_config_matches_the_server_and_really_starts_it(tmp_path):
    """`mcp.example.json` is what the quickstart tells people to copy. Every entry must name a valid caller and
    start the real server from a DIFFERENT working directory (clients often ignore `cwd`), via PYTHONPATH."""
    from mcp import StdioServerParameters
    from src.config import REPO_ROOT
    from src.mcp_server.models import CALLERS

    servers = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))["mcpServers"]
    assert {e["env"]["CALLER_TEAM"] for e in servers.values()} == set(CALLERS)      # one entry per persona
    for name, e in servers.items():
        assert e["command"] == f"{PLACEHOLDER}/.venv/bin/python" and e["env"]["PYTHONPATH"] == PLACEHOLDER, name
        assert e["args"] == ["-m", "src.mcp_server.findings_server"], name
        assert set(e["env"]) == {"CALLER_TEAM", "PYTHONPATH"}, name                 # no secrets in the example
        # same entry with the placeholder filled in (CI has no .venv, so use the running interpreter)
        params = StdioServerParameters(command=sys.executable, args=e["args"], cwd=str(tmp_path),
                                       env={**e["env"], "PYTHONPATH": str(REPO_ROOT)})
        with McpConnection(e["env"]["CALLER_TEAM"], params=params) as conn:
            assert set(conn.tool_schemas) == {"list_findings", "get_finding", "find_by_cve"}, name
