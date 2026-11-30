"""Assembles one agent session: who is asking, which tools, which prompt versions.

`run_agent(question, ...)` in the plan's AD11 is this module's `Session.ask`: a plain
function that takes a question and returns a JSON-serialisable trace, so Part 4 can
wrap it in an API without touching the loop.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date

from src.agent.config import Limits
from src.agent.llm import ChatModel
from src.agent.loop import run_agent
from src.agent.registry import load_descriptors, load_system_prompt, tool_specs
from src.agent.tools import Tool, ToolContext, build_toolbox, default_retriever_factory
from src.mcp_server.store import FindingsStore, check_caller

DEFAULT_SYSTEM_VERSION = "v1"
DEFAULT_TOOLS_VERSION = "v1"


def today() -> str:
    """`TODAY` env freezes the date so date-dependent answers are reproducible in evals."""
    return os.environ.get("TODAY") or date.today().isoformat()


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

    def ask(self, model: ChatModel, question: str) -> dict:
        trace = run_agent(model, question, self.toolbox, self.specs, self.system, self.limits,
                          guard=self.guard, faults=self.faults)
        trace.update(caller=self.caller, system_version=self.system_version,
                     tools_version=self.tools_version, today=today())
        return trace


def build_session(caller: str = "security", *, system_version: str = DEFAULT_SYSTEM_VERSION,
                  tools_version: str = DEFAULT_TOOLS_VERSION, limits: Limits | None = None,
                  store: FindingsStore | None = None, retriever_factory=default_retriever_factory,
                  names: list[str] | None = None, guard=None, faults=None, warm: bool = True) -> Session:
    caller = check_caller(caller)
    ctx = ToolContext(caller=caller, store=store or FindingsStore(), retriever_factory=retriever_factory)
    toolbox = build_toolbox(ctx)
    if names is not None:
        toolbox = {n: t for n, t in toolbox.items() if n in names}
    specs = tool_specs(load_descriptors(tools_version), toolbox)
    system = load_system_prompt(system_version, today(), caller)
    if warm and "search_corpus" in toolbox:
        ctx.warm()
    return Session(caller=caller, system=system, toolbox=toolbox, specs=specs, ctx=ctx,
                   limits=limits or Limits.from_env(), system_version=system_version,
                   tools_version=tools_version, guard=guard, faults=faults)
