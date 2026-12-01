"""CLI for the Part 3 agent.

    python3 main.py --agent "Which high severity findings are open?"
    python3 main.py --agent "Are we affected by CVE-2022-0847?" --as data
    python3 main.py --agent "..." --model ollama --json

`--as` is the persona that is asking (security sees everything; data/dev/devops see
only their own team's findings). It is a HOST setting: the model cannot change it.
"""

from __future__ import annotations

import argparse
import json
import sys

from src.agent.config import Limits
from src.agent.faults import FaultInjector
from src.agent.guard import CONFIRM, READ_ONLY, Guard
from src.agent.llm import make_chat_model
from src.agent.runtime import build_session
from src.mcp_server.models import CALLERS


def ask_person(name: str, args: dict) -> bool:
    """The human confirmation channel: the ONLY way a side effect can be approved."""
    print(f"\n  The agent wants to run {name}:")
    for k, v in args.items():
        print(f"      {k}: {v}")
    return input("  Approve? [y/N] ").strip().lower() in ("y", "yes")


def show(trace: dict) -> None:
    for c in trace["tool_calls"]:
        print(f"  step {c['step']}: {c['name']}({c['args']}) -> {c['status']}"
              f"{' x' + str(c['attempts']) if c.get('attempts', 0) > 1 else ''}: {c['result'][:140]!r}")
    if trace.get("pending_action"):
        print(f"\nAWAITING CONFIRMATION: {trace['pending_action']['tool']} {trace['pending_action']['args']}")
    if trace["answer"] is not None:
        print(f"\n{trace['answer']}")
    else:
        print(f"\nSTOPPED: {trace['stop']} — {trace['stop_detail']}")
        if trace.get("partial"):
            print(trace["partial"]["message"])
            if trace["partial"]["sources_seen"]:
                print("sources seen: " + ", ".join(trace["partial"]["sources_seen"]))
    usd = f"${trace['usd']:.5f}" if trace["usd"] is not None else "n/a"
    print(f"\n  stop={trace['stop']} | {len(trace['steps'])} model calls | {len(trace['tool_calls'])} tool calls | "
          f"{trace['tokens_in'] + trace['tokens_out']} tokens | {usd} | {trace['seconds']}s | as={trace['caller']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ask the security-findings agent a question (Part 3)")
    ap.add_argument("question", nargs="+")
    ap.add_argument("--as", dest="caller", default="security", choices=list(CALLERS),
                    help="who is asking: security sees all findings, data/dev/devops only their own team's")
    ap.add_argument("--model", default=None, choices=["gemini", "ollama"], help="default: AGENT_MODEL or gemini")
    ap.add_argument("--system", default="v2", help="system prompt version (prompts/agent/system-vN.md)")
    ap.add_argument("--tools", default="v3", help="tool descriptor version (prompts/agent/tools-vN.json)")
    ap.add_argument("--max-steps", type=int, default=None)
    ap.add_argument("--mcp", action="store_true",
                    help="serve the findings tools from the MCP server (a subprocess; access policy enforced there)")
    ap.add_argument("--read-only", action="store_true", help="no side effects at all in this session")
    ap.add_argument("--json", action="store_true", help="print the full trace as JSON instead")
    args = ap.parse_args(argv)

    limits = Limits.from_env()
    if args.max_steps is not None:
        limits = Limits(**{**limits.as_dict(), "max_steps": args.max_steps})
    model = make_chat_model(args.model)
    # Side effects need a person: interactive terminal -> prompt; otherwise no channel, and the
    # run stops with `awaiting_confirmation` instead of acting.
    guard = Guard(READ_ONLY if args.read_only else CONFIRM,
                  confirm=ask_person if sys.stdin.isatty() else None)
    faults = FaultInjector.from_env()
    if faults:
        print(f"WARNING: fault injection is ON (FAULTS={faults.spec!r}); tool failures are simulated.\n",
              file=sys.stderr)
    session = build_session(args.caller, system_version=args.system, tools_version=args.tools,
                            limits=limits, guard=guard, faults=faults, use_mcp=args.mcp)
    try:
        trace = session.ask(model, " ".join(args.question))
    finally:
        session.close()
    if args.json:
        json.dump(trace, sys.stdout, ensure_ascii=False, indent=1)
        print()
    else:
        print(f"model={trace['model']} system={args.system} tools={args.tools}\n")
        show(trace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
