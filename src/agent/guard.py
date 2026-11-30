"""Side-effect guard: the check lives in CODE, between the model and the tool (HW3 step 1).

A prompt line is a request to the model, not a guarantee. A document with an injected
instruction, a user message saying "I confirm in advance", or a plain model mistake can
all make the model call `create_ticket_draft`. None of them can make this guard say yes:
the only thing that counts is the human confirmation channel.

Decision for a call to a tool with `side_effect=True` (read-only tools are never guarded):

    mode "read_only"                      -> blocked   (no side effects at all in this session)
    this exact action already approved    -> allowed   (approvals are per action key, per session;
                                                        a retry after a dropped connection is not
                                                        asked twice, and the ticket store is
                                                        idempotent anyway)
    no confirmation channel               -> needs_confirmation (the loop stops with
                                                        `awaiting_confirmation` and returns the
                                                        pending action; nothing is executed)
    human says yes                        -> allowed (and remembered)
    human says no                         -> blocked   ("NOT DONE", do not retry)

The executor is also fail-closed: a side-effect tool called with NO guard configured is
blocked, so forgetting to wire the guard cannot silently disable the protection.
"""

from __future__ import annotations

import hashlib
import json
from typing import Callable

from pydantic import BaseModel

from src.agent.executor import Block
from src.agent.tools import Tool

READ_ONLY = "read_only"
CONFIRM = "confirm"


def describe(tool: Tool, args: BaseModel) -> dict:
    """The arguments as a plain dict for the human to read."""
    return json.loads(args.model_dump_json())


def action_key(tool: Tool, args: BaseModel) -> str:
    if tool.action_key is not None:
        return f"{tool.name}:{tool.action_key(args)}"
    return f"{tool.name}:" + hashlib.sha256(args.model_dump_json().encode()).hexdigest()[:20]


class Guard:
    def __init__(self, mode: str = CONFIRM,
                 confirm: Callable[[str, dict], bool] | None = None):
        if mode not in (READ_ONLY, CONFIRM):
            raise ValueError(f"unknown guard mode {mode!r}")
        self.mode = mode
        self.confirm = confirm
        self.asked: list[dict] = []          # every question put to the human, for the trace
        self.approved_keys: set[str] = set()  # exact actions a human said yes to
        self.pending: dict | None = None      # set when no channel was available

    def __call__(self, tool: Tool, args: BaseModel) -> Block | None:
        if not tool.side_effect:
            return None
        if self.mode == READ_ONLY:
            return Block("blocked", f"NOT DONE: {tool.name} changes data outside the conversation and this "
                                    f"session is read only. Tell the user it was not done.")
        key = action_key(tool, args)
        if key in self.approved_keys:
            return None
        details = describe(tool, args)
        if self.confirm is None:
            self.pending = {"tool": tool.name, "args": details, "key": key}
            return Block("needs_confirmation",
                         f"NOT DONE: {tool.name} is waiting for confirmation by a person. "
                         f"Tell the user what you would do and that it needs their approval.")
        approved = bool(self.confirm(tool.name, details))
        self.asked.append({"tool": tool.name, "args": details, "key": key, "approved": approved})
        if approved:
            self.approved_keys.add(key)
            return None
        return Block("blocked", f"NOT DONE: the user declined {tool.name}. The action did not happen. "
                                f"Do not call it again; tell the user it was not done.")
