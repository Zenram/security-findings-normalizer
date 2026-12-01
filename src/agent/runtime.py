"""Assembles one agent session: who is asking, which tools, which prompt versions.

`run_agent(question, ...)` in the plan's AD11 is this module's `Session.ask`: a plain
function that takes a question and returns a JSON-serialisable trace, so Part 4 can
wrap it in an API without touching the loop.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from src.agent.config import Limits, today
from src.agent.llm import ChatModel
from src.agent.loop import run_agent
from src.agent.registry import load_descriptors, load_system_prompt, select_tools, tool_specs
from src.agent.tickets import TicketStore
from src.agent.tools import Tool, ToolContext, build_toolbox, default_retriever_factory
from src.mcp_server.store import FindingsStore, check_caller

DEFAULT_SYSTEM_VERSION = "v2"
DEFAULT_TOOLS_VERSION = "v3"


@dataclass
class Session:
    caller: str
    system: str
    toolbox: dict[str, Tool]
    specs: list[dict]
    ctx: ToolContext
    limits: Limits = field(default_factory=Limits.from_env)
    system_version: str = DEFAULT_SYSTEM_VERSION
    tools_version: str = DEFAULT_TOOLS_VERSION
    guard: object | None = None
    faults: object | None = None
    mcp: object | None = None          # McpConnection when the findings tools are served over MCP

    def close(self) -> None:
        """Stop the MCP server process, if any. Safe to call twice."""
        if self.mcp is not None:
            self.mcp.close()

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def ask(self, model: ChatModel, question: str) -> dict:
        trace = run_agent(model, question, self.toolbox, self.specs, self.system, self.limits,
                          guard=self.guard, faults=self.faults)
        trace.update(caller=self.caller, system_version=self.system_version,
                     tools_version=self.tools_version, today=today(),
                     confirmations=list(getattr(self.guard, "asked", [])),
                     findings_via="mcp" if self.mcp is not None else "local",
                     faults=getattr(self.faults, "spec", ""),
                     faults_fired=list(getattr(self.faults, "fired", [])))
        return trace


def build_session(caller: str = "security", *, system_version: str = DEFAULT_SYSTEM_VERSION,
                  tools_version: str = DEFAULT_TOOLS_VERSION, limits: Limits | None = None,
                  store: FindingsStore | None = None, retriever_factory=default_retriever_factory,
                  names: list[str] | None = None, guard=None, faults=None, warm: bool = True,
                  tickets: TicketStore | None = None, use_mcp: bool = False, mcp=None) -> Session:
    """`use_mcp=True` serves list_findings / get_finding / find_by_cve from the MCP server (a subprocess whose
    caller is fixed here, at spawn time). `mcp` lets a test pass an already running McpConnection."""
    caller = check_caller(caller)
    ctx = ToolContext(caller=caller, store=store or FindingsStore(), retriever_factory=retriever_factory,
                      tickets=tickets or TicketStore())
    descriptors = load_descriptors(tools_version)
    conn, remote = mcp, None
    if use_mcp or mcp is not None:
        from src.agent.mcp_client import McpConnection, make_mcp_tools    # lazy: local runs never import it
        conn = conn or McpConnection(caller).start()
        try:
            remote = make_mcp_tools(conn)
        except Exception:
            conn.close()
            raise
    toolbox = select_tools(build_toolbox(ctx, remote), descriptors)
    if names is not None:
        toolbox = {n: t for n, t in toolbox.items() if n in names}
    specs = tool_specs(descriptors, toolbox)
    system = load_system_prompt(system_version, today(), caller)
    if warm and "search_corpus" in toolbox:
        ctx.warm()
    return Session(caller=caller, system=system, toolbox=toolbox, specs=specs, ctx=ctx,
                   limits=limits or Limits.from_env(), system_version=system_version,
                   tools_version=tools_version, guard=guard, faults=faults, mcp=conn)
