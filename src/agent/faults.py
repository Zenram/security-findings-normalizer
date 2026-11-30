"""Deterministic failure injection for tools (HW3 step 1: `FAULTS=timeout,schema`).

Wraps the real tool call at the executor's single choke-point, so it covers every tool,
local or (Step 2) MCP. No randomness: a fault either fires or it does not, so a failing
task can be reproduced exactly.

Spec, comma separated:   [tool:]fault[*N]
    FAULTS=timeout                              every tool times out, every time
    FAULTS=search_corpus:http503                search_corpus answers 503, every time
    FAULTS=search_corpus:http503*2              ... only the first 2 calls, then it works
    FAULTS=get_finding:schema                   get_finding's first result field is renamed
    FAULTS=create_ticket_draft:commit_then_timeout   the ticket IS written, then the call times out

Faults:
    timeout | http429 | http503   the call fails with a transient error (retry-safe tools are retried)
    schema                        the call works but the API "changed format": first key renamed
    commit_then_timeout           the real call runs (side effect committed), THEN it times out:
                                  proves a retry or a repeat cannot create a duplicate
"""

from __future__ import annotations

import os
from typing import Callable

from src.agent.tools import Tool, TransientError

FAULT_NAMES = ("timeout", "http429", "http503", "schema", "commit_then_timeout")
_TRANSIENT_KIND = {"timeout": "timeout", "http429": "http_429", "http503": "http_503"}


class FaultSpecError(ValueError):
    pass


def parse_spec(spec: str | None) -> list[dict]:
    rules = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        times = None
        if "*" in part:
            part, n = part.rsplit("*", 1)
            try:
                times = int(n)
            except ValueError as e:
                raise FaultSpecError(f"bad repeat count in {part}*{n!r}") from e
            if times < 1:
                raise FaultSpecError("repeat count must be >= 1")
        tool, _, fault = part.rpartition(":")
        if fault not in FAULT_NAMES:
            raise FaultSpecError(f"unknown fault {fault!r}; expected one of {FAULT_NAMES}")
        rules.append({"tool": tool or "*", "fault": fault, "times": times, "fired": 0})
    return rules


class FaultInjector:
    def __init__(self, spec: str | None = None):
        self.spec = spec or ""
        self.rules = parse_spec(spec)
        self.fired: list[dict] = []          # [{"tool", "fault"}] in order, for the trace

    @classmethod
    def from_env(cls) -> "FaultInjector | None":
        spec = os.environ.get("FAULTS")
        return cls(spec) if spec else None

    def _rule_for(self, tool: Tool) -> dict | None:
        for r in self.rules:
            if r["tool"] in ("*", tool.name) and (r["times"] is None or r["fired"] < r["times"]):
                return r
        return None

    def run(self, tool: Tool, call: Callable[[], dict]) -> dict:
        rule = self._rule_for(tool)
        if rule is None:
            return call()
        rule["fired"] += 1
        self.fired.append({"tool": tool.name, "fault": rule["fault"]})
        fault = rule["fault"]
        if fault in _TRANSIENT_KIND:
            raise TransientError(_TRANSIENT_KIND[fault], f"injected {fault}")
        if fault == "commit_then_timeout":
            call()                                          # the side effect really happens...
            raise TransientError("timeout", "injected: committed, then timed out")
        result = call()                                     # schema: works, but the shape changed
        if isinstance(result, dict) and result:
            first = next(iter(result))
            return {(f"{k}_renamed" if k == first else k): v for k, v in result.items()}
        return result
