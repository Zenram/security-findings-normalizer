"""MCP client for the agent host (HW3 step 2).

The three findings tools live in `src/mcp_server/findings_server.py`, a separate process. This
module starts it, keeps ONE connection open for the whole `Session`, and wraps each remote tool
into the same `Tool` dataclass the local tools use, so `execute_tool` stays the single choke
point: argument validation, timeout, retry, result validation, the size cap and fault injection
all apply to MCP tools without any special case.

Threading: `execute_tool` runs a tool in a worker THREAD, and the MCP client is async. So the
connection lives in a dedicated thread with its own event loop, held by ONE long-lived task
(anyio requires a cancel scope to be exited by the task that entered it), and `call()` is a
plain blocking function that hands a coroutine to that loop.

Identity: the caller is fixed when the server process is spawned (environment variable
CALLER_TEAM). Nothing the model sends can change it; to ask as someone else you need a new Session.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sys
import threading
from pathlib import Path
from typing import Callable

from mcp import Client, MCPError, StdioServerParameters
from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT
from pydantic import BaseModel

from src.agent.tools import Tool, ToolAccessDenied, ToolError, ToolNotFound, TransientError
from src.config import REPO_ROOT
from src.mcp_server.findings_server import CALLER_ENV
from src.mcp_server.models import (
    FindByCveArgs,
    FindByCveResult,
    GetFindingArgs,
    GetFindingResult,
    ListFindingsArgs,
    ListFindingsResult,
)

SERVER_MODULE = "src.mcp_server.findings_server"
START_TIMEOUT = 30.0          # the server loads the 28 snapshot files; seconds, not minutes
CALL_TIMEOUT = 15.0           # transport timeout; the executor's per-tool timeout (10 s) fires first
CLOSE_TIMEOUT = 5.0

# The tools this host expects the server to offer, with the argument and result models it validates with.
REMOTE_TOOLS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "list_findings": (ListFindingsArgs, ListFindingsResult),
    "get_finding": (GetFindingArgs, GetFindingResult),
    "find_by_cve": (FindByCveArgs, FindByCveResult),
}

_DENIED_MARKER = "ACCESS DENIED: "
_NOT_FOUND_MARKER = "NOT FOUND: "


class McpStartError(RuntimeError):
    """The server did not start, or does not offer what the host expects. Raised at session build
    time, loudly, instead of failing later inside a model run."""


def server_params(caller: str, *, python: str = sys.executable, cwd: Path | str = REPO_ROOT) -> StdioServerParameters:
    """How the server process is started. Its environment is the MCP SDK's small safe default plus
    CALLER_TEAM, NOT a copy of ours: the server has no use for GEMINI_API_KEY and must not get it."""
    return StdioServerParameters(command=python, args=["-m", SERVER_MODULE], env={CALLER_ENV: caller}, cwd=str(cwd))


def classify_failure(e: BaseException) -> ToolError:
    """A transport-level exception (not a tool error returned by the server) -> a tool error the
    executor understands. Timeouts and a dead server are transient, so retry-safe tools are retried
    with backoff and then reported as `service_unavailable`."""
    if isinstance(e, (concurrent.futures.TimeoutError, asyncio.TimeoutError, TimeoutError)):
        return TransientError("timeout", "the MCP server did not answer in time")
    if isinstance(e, MCPError):
        code = e.error.code
        if code == REQUEST_TIMEOUT:
            return TransientError("timeout", "the MCP server did not answer in time")
        if code == CONNECTION_CLOSED:
            return TransientError("transport", "the MCP server connection is closed")
        return ToolError(f"MCP protocol error {code}: {e.error.message}")
    return TransientError("transport", f"MCP transport failure: {type(e).__name__}")


def result_to_dict(result) -> dict:
    """Turn a CallToolResult into the dict the tool's Pydantic result model validates.
    A server error becomes a ToolError subclass; the marker text decides which."""
    text = "\n".join(c.text for c in result.content if getattr(c, "type", None) == "text")
    if result.is_error:
        if _DENIED_MARKER in text:
            raise ToolAccessDenied(text.split(_DENIED_MARKER, 1)[1].strip())
        if _NOT_FOUND_MARKER in text:
            raise ToolNotFound(text.split(_NOT_FOUND_MARKER, 1)[1].strip())
        raise ToolError(text[:300] or "the MCP server reported an error")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = result.structured_content
    if not isinstance(data, dict):
        raise ToolError("the MCP server returned something that is not a JSON object")
    return data


class McpConnection:
    """One running findings server for one caller. Use as a context manager or call `close()`."""

    def __init__(self, caller: str, *, params: StdioServerParameters | None = None,
                 start_timeout: float = START_TIMEOUT, call_timeout: float = CALL_TIMEOUT):
        self.caller = caller
        self._params = params or server_params(caller)
        self._start_timeout = start_timeout
        self.call_timeout = call_timeout
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._client: Client | None = None
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self.tool_schemas: dict[str, dict] = {}
        self.calls = 0                       # how many tool calls really went over the wire (for tests / trace)

    # ---- lifecycle ----------------------------------------------------------

    def start(self) -> "McpConnection":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=lambda: asyncio.run(self._main()), name="mcp-client", daemon=True)
        self._thread.start()
        if not self._ready.wait(self._start_timeout):
            self.close()
            raise McpStartError(f"the MCP server did not start within {self._start_timeout:.0f}s")
        if self._error is not None:
            err, self._error = self._error, None
            self.close()
            raise McpStartError(f"the MCP server failed to start: {type(err).__name__}: {err}") from err
        return self

    async def _main(self) -> None:
        try:
            async with Client(self._params, read_timeout_seconds=self.call_timeout) as client:
                listed = (await client.list_tools()).tools
                self.tool_schemas = {t.name: t.input_schema for t in listed}
                self._loop, self._stop, self._client = asyncio.get_running_loop(), asyncio.Event(), client
                self._ready.set()
                await self._stop.wait()
        except BaseException as e:  # noqa: BLE001 - reported to start() / call()
            self._error = e
        finally:
            self._client = None
            self._ready.set()

    def close(self) -> None:
        loop, stop, thread = self._loop, self._stop, self._thread
        if loop is not None and stop is not None and thread is not None and thread.is_alive():
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:             # loop already closed
                pass
        if thread is not None:
            thread.join(CLOSE_TIMEOUT)
        self._thread = None

    def __enter__(self) -> "McpConnection":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def alive(self) -> bool:
        return self._client is not None and self._thread is not None and self._thread.is_alive()

    # ---- calls --------------------------------------------------------------

    def verify_tools(self, expected: dict[str, tuple[type[BaseModel], type[BaseModel]]] = REMOTE_TOOLS) -> None:
        """The host validates with its own models, so the server must offer the same tools with the same
        argument names. A mismatch is a deployment error: say so now, not as a confusing failure mid-run."""
        for name, (args_model, _) in expected.items():
            schema = self.tool_schemas.get(name)
            if schema is None:
                raise McpStartError(f"the MCP server does not offer the tool {name!r} (offers {sorted(self.tool_schemas)})")
            remote, local = set(schema.get("properties", {})), set(args_model.model_fields)
            if remote != local:
                raise McpStartError(f"{name}: the server takes {sorted(remote)} but the host expects {sorted(local)}")

    def call(self, name: str, args: dict) -> dict:
        """Blocking call from any thread. Never returns an error as data: raises ToolAccessDenied /
        ToolNotFound / ToolError for what the server said, TransientError for a timeout or a dead server."""
        if not self.alive or self._loop is None or self._client is None:
            raise TransientError("transport", "the MCP server is not running")
        client = self._client
        future = asyncio.run_coroutine_threadsafe(
            client.call_tool(name, args, read_timeout_seconds=self.call_timeout), self._loop)
        try:
            result = future.result(self.call_timeout + 2.0)
        except BaseException as e:  # noqa: BLE001
            future.cancel()
            raise classify_failure(e) from e
        self.calls += 1
        return result_to_dict(result)


# ------------------------------------------------------------------------ wrapping into Tools

def make_mcp_tools(conn: McpConnection) -> dict[str, Tool]:
    """The three findings tools as `Tool`s whose `fn` is a call to the server. Same argument and
    result models as the local versions, so the executor validates both directions as before."""
    conn.verify_tools()

    def remote(name: str) -> Callable[[BaseModel], dict]:
        def fn(args: BaseModel) -> dict:
            return conn.call(name, args.model_dump(exclude_none=True))
        return fn

    return {name: Tool(name, args_model, result_model, remote(name), retry_safe=True, via="mcp")
            for name, (args_model, result_model) in REMOTE_TOOLS.items()}
