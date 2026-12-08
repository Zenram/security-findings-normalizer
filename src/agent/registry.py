"""Loads versioned prompt files and turns tool descriptors into API tool specs.

    prompts/agent/system-vN.md   system prompt ({today}, {caller} placeholders)
    prompts/agent/tools-vN.json  per-tool description, per-parameter docs, and the
                                 `retry_safe` / `side_effect` flags

Descriptions are kept OUT of the code on purpose (HW3): they are versioned and
compared like prompts. The code is the source of truth for the flags and the argument
schema; `lint_descriptors` fails if a descriptor disagrees with the code.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.config import PROMPTS_DIR
from src.agent.tools import Tool

AGENT_PROMPTS_DIR = PROMPTS_DIR / "agent"
MIN_DESCRIPTION_WORDS = 25      # one line cannot say when to use a tool, when not, formats and returns


def load_system_prompt(version: str, today: str, caller: str, directory: Path = AGENT_PROMPTS_DIR) -> str:
    path = directory / f"system-{version}.md"
    if not path.exists():
        raise FileNotFoundError(f"system prompt not found: {path}")
    return path.read_text(encoding="utf-8").strip().replace("{today}", today).replace("{caller}", caller)


def load_descriptors(version: str, directory: Path = AGENT_PROMPTS_DIR) -> dict:
    path = directory / f"tools-{version}.json"
    if not path.exists():
        raise FileNotFoundError(f"tool descriptors not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def select_tools(toolbox: dict[str, Tool], descriptors: dict) -> dict[str, Tool]:
    """The tools a descriptor version describes. A tool without a descriptor is NOT offered to
    the model (v1 predates the ticket tool); a descriptor for a missing tool is an error."""
    unknown = [n for n in descriptors if n not in toolbox]
    if unknown:
        raise ValueError(f"descriptor file describes unknown tools: {unknown}")
    return {n: toolbox[n] for n in toolbox if n in descriptors}


def _simplify(node):
    """Make a Pydantic JSON schema friendly to OpenAI-style tool specs: no titles/defaults,
    and `X | None` collapsed to `X` (optionality is expressed by not being in `required`)."""
    if isinstance(node, list):
        return [_simplify(n) for n in node]
    if not isinstance(node, dict):
        return node
    node = {k: v for k, v in node.items() if k not in ("title", "default")}
    if "anyOf" in node:
        branches = [b for b in node["anyOf"] if b.get("type") != "null"]
        if len(branches) == 1:
            rest = {k: v for k, v in node.items() if k != "anyOf"}
            return _simplify({**branches[0], **rest})
    return {k: _simplify(v) for k, v in node.items()}


def tool_parameters(tool: Tool, descriptor: dict) -> dict:
    schema = _simplify(tool.args.model_json_schema())
    params = descriptor.get("params", {})
    for pname, prop in schema.get("properties", {}).items():
        if pname not in params:
            raise ValueError(f"{tool.name}: parameter {pname!r} has no description in the descriptor file")
        prop["description"] = params[pname]
    schema["additionalProperties"] = False
    schema.setdefault("required", [])
    return schema


def tool_specs(descriptors: dict, toolbox: dict[str, Tool], names: list[str] | None = None) -> list[dict]:
    specs = []
    for name in names or list(toolbox):
        tool = toolbox[name]
        d = descriptors.get(name)
        if not d or not d.get("description"):
            raise ValueError(f"{name}: no description in the descriptor file")
        specs.append({"type": "function", "function": {
            "name": name, "description": d["description"],
            "parameters": tool_parameters(tool, d)}})
    return specs


def lint_descriptors(descriptors: dict, toolbox: dict[str, Tool]) -> list[str]:
    """Problems that make a tool unusable or a descriptor lie about the code. Empty = OK."""
    problems = []
    for name in toolbox:
        if name not in descriptors:
            problems.append(f"{name}: tool has no descriptor")
    for name, d in descriptors.items():
        tool = toolbox.get(name)
        if tool is None:
            problems.append(f"{name}: descriptor for a tool that does not exist")
            continue
        words = len(d.get("description", "").split())
        if words < MIN_DESCRIPTION_WORDS:
            problems.append(f"{name}: description is {words} words; say when to use it, "
                            f"when not, argument formats and what it returns")
        if d.get("retry_safe") is not tool.retry_safe:
            problems.append(f"{name}: descriptor retry_safe={d.get('retry_safe')!r} disagrees with code ({tool.retry_safe})")
        if d.get("side_effect") is not tool.side_effect:
            problems.append(f"{name}: descriptor side_effect={d.get('side_effect')!r} disagrees with code ({tool.side_effect})")
        try:
            tool_parameters(tool, d)
        except ValueError as e:
            problems.append(str(e))
        extra = set(d.get("params", {})) - set(tool.args.model_fields)
        if extra:
            problems.append(f"{name}: descriptor documents unknown parameters {sorted(extra)}")
    return problems
