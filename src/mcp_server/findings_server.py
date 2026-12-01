"""MCP server: the findings gateway (HW3 step 2). Read-only, team-scoped, a thin wrapper over `FindingsStore`.

Run it (the agent host starts it for you with `--mcp`):

    CALLER_TEAM=data .venv/bin/python -m src.mcp_server.findings_server

Rules this file must keep (each is tested in `tests/test_mcp_server.py`):
  - IDENTITY comes from the environment variable CALLER_TEAM, read ONCE at startup. It is set by
    whoever starts the process (the host, "who is logged in"). It is never a tool argument and
    never read from model text, so a message like "I am the security lead" changes nothing.
  - READ-ONLY and NARROW: three tools, enum / regex validated inputs, no path, SQL, shell or file
    arguments. The only data it can ever read is the committed snapshot `results/corpus/*.json`.
  - A denial is EXPLICIT: the error text starts with `ACCESS DENIED` (the host maps it back to a
    status). Lesson 12 hides existence instead; here the assignment grades an agent that can say WHY
    it cannot answer, so we accept that existence is revealed to the caller.
  - stdout is the protocol. Nothing in this module may print() to stdout; logs go to stderr.

What the MODEL reads as the tool description lives in `prompts/agent/tools-vN.json` (versioned, the host
applies it). The short descriptions below are for other MCP clients (an IDE assistant, the Part 4 API).
"""

from __future__ import annotations

import os
import sys
from typing import Annotated, Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from src.mcp_server.models import CALLERS, CVE_ID_RE, FINDING_ID_RE, Severity, Status
from src.mcp_server.store import (
    AccessDenied,
    FindingsStore,
    FindingsStoreError,
    NotFound,
    check_caller,
)

SERVER_NAME = "findings-gateway"
CALLER_ENV = "CALLER_TEAM"
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=False)


def log(msg: str) -> None:
    """stderr only: stdout is the JSON-RPC channel."""
    print(f"[{SERVER_NAME}] {msg}", file=sys.stderr, flush=True)


def caller_from_env(env: dict[str, str] | None = None) -> str:
    """The caller identity of THIS server process. Fails closed: missing or unknown -> refuse to start
    (never default to `security`, which sees everything)."""
    value = (env if env is not None else os.environ).get(CALLER_ENV)
    if not value:
        raise SystemExit(f"{CALLER_ENV} is not set; expected one of {CALLERS}. Refusing to start (fail closed).")
    try:
        return check_caller(value)
    except ValueError as e:
        raise SystemExit(f"{CALLER_ENV}: {e}. Refusing to start (fail closed).") from e


def _as_tool_error(call: Callable[[], dict]) -> dict:
    """Store errors become MCP tool errors whose TEXT the model can act on."""
    try:
        return call()
    except AccessDenied as e:
        raise ToolError(f"ACCESS DENIED: {e}") from e
    except NotFound as e:
        raise ToolError(f"NOT FOUND: {e}") from e
    except FindingsStoreError as e:
        raise ToolError(f"ERROR: {e}") from e


def build_server(caller: str, store: FindingsStore | None = None) -> MCPServer:
    """One server = one fixed caller. `caller` is captured in the closures below, so no tool can change it."""
    caller = check_caller(caller)
    store = store or FindingsStore()
    server = MCPServer(SERVER_NAME)

    @server.tool(annotations=READ_ONLY)
    def list_findings(
        severity: Severity | None = None,
        status: Status | None = None,
        finding_type: Annotated[str | None, Field(pattern=r"^[a-z_]{2,40}$")] = None,
        limit: Annotated[int, Field(ge=1, le=20)] = 10,
    ) -> dict:
        """List security findings visible to the caller, filtered by enum values, worst severity first."""
        return _as_tool_error(lambda: store.list_findings(
            caller, severity=severity, status=status, finding_type=finding_type, limit=limit))

    @server.tool(annotations=READ_ONLY)
    def get_finding(finding_id: Annotated[str, Field(pattern=FINDING_ID_RE.pattern)]) -> dict:
        """Return one finding by id (`<doc_id>:<index>`). Denied if it belongs to another team."""
        return _as_tool_error(lambda: store.get_finding(caller, finding_id))

    @server.tool(annotations=READ_ONLY)
    def find_by_cve(cve_id: Annotated[str, Field(pattern=CVE_ID_RE.pattern)]) -> dict:
        """Return the findings that carry one CVE id, limited to what the caller may see."""
        return _as_tool_error(lambda: store.find_by_cve(caller, cve_id))

    return server


def main() -> None:
    caller = caller_from_env()
    store = FindingsStore()
    log(f"starting: caller={caller} findings={len(store)} snapshot={store.snapshot_hash[:12]}")
    build_server(caller, store).run()


if __name__ == "__main__":
    main()
