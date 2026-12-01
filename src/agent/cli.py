"""CLI for the Part 3 agent.

    python3 main.py --agent "Which high severity findings are open?"
    python3 main.py --agent "Are we affected by CVE-2022-0847?" --as data
    python3 main.py --agent "..." --model ollama --json
    python3 main.py --agent --chat --as data --user vlad          # a conversation with memory

`--as` is the persona that is asking (security sees everything; data/dev/devops see
only their own team's findings). It is a HOST setting: the model cannot change it.
`--user` is whose long-term memory is used (preferences and feedback rules); default `vlad`. Memory never
decides access: that is `--as`.

Chat commands:  /up  /down <comment>  /new  /memory  /forget  /help  /quit
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

from src.config import REPO_ROOT

from src.agent.config import Limits
from src.agent.faults import FaultInjector
from src.agent.guard import CONFIRM, READ_ONLY, Guard
from src.agent.llm import make_chat_model
from src.agent.memory import MEMORY_DIR, MemoryStore
from src.agent.runtime import DEFAULT_SYSTEM_VERSION, DEFAULT_TOOLS_VERSION, build_session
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


DEFAULT_USER = "vlad"                               # same default as `make` (AGENT_USER)
CHAT_LOG_DIR = REPO_ROOT / "outbox" / "chats"      # gitignored; one JSONL file per user, one line per turn
CHAT_HELP = ("/up                 the last answer was good (stores nothing)\n"
             "/down <comment>     the last answer was bad: your comment becomes a style rule for the next answers\n"
             "/new                start a new conversation (history is cleared, memory is kept)\n"
             "/memory             show what is remembered about you\n"
             "/forget             delete everything remembered about you\n"
             "/quit               leave")


def log_turn(user: str, trace: dict, directory: Path = CHAT_LOG_DIR) -> None:
    """One compact line per turn (question, answer, stop, tools, cost): the interactive session log. Full traces
    stay in the eval results; this is for reading back a conversation."""
    directory.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9_\-]", "_", user) or "default"
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "question": trace["question"], "answer": trace["answer"],
            "stop": trace["stop"], "tools": [c["name"] for c in trace["tool_calls"]],
            "critic": len(trace.get("critic", [])), "usd": trace["usd"], "seconds": trace["seconds"]}
    with open(directory / f"{name}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def chat_loop(session, model, *, read=input, out=print, log_dir: Path | None = CHAT_LOG_DIR) -> None:
    """The conversation. `read` and `out` are injectable so the loop is testable without a terminal."""
    out(f"Chat as '{session.caller}' (memory of user '{session.user_id}'). Type /help for commands.")
    while True:
        try:
            line = read("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            out("")
            return
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        if cmd in ("/quit", "/exit"):
            return
        if cmd == "/help":
            out(CHAT_HELP)
        elif cmd == "/new":
            session.new_conversation()
            out("New conversation. Your memory is kept.")
        elif cmd == "/up":
            out("Thanks." if session.last_turn else "Nothing to rate yet.")
        elif cmd == "/down":
            if not session.last_turn:
                out("Nothing to rate yet.")
            elif session.feedback("down", rest):
                out("Noted. I will apply this to the next answers: " + rest.strip())
            else:
                out("Not stored. Add a short comment about the form of the answer, for example: /down Too long, use two sentences.")
        elif cmd == "/memory":
            mem = session.memory
            facts = mem.profile(session.user_id) if mem else {}
            rules = mem.rules(session.user_id) if mem else []
            out("\n".join([f"  {k}: {v}" for k, v in facts.items()] + [f"  rule: {r}" for r in rules]) or "Nothing is remembered.")
        elif cmd == "/forget":
            if session.memory:
                session.memory.forget(session.user_id)
            out("Everything remembered about you was deleted.")
        elif line.startswith("/"):
            out("Unknown command. Type /help.")
        else:
            trace = session.ask(model, line)
            show(trace)
            if log_dir is not None:
                log_turn(session.user_id, trace, log_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ask the security-findings agent a question (Part 3)")
    ap.add_argument("question", nargs="*")
    ap.add_argument("--chat", action="store_true", help="interactive conversation with memory and /up /down feedback")
    ap.add_argument("--user", default=DEFAULT_USER, help=f"whose long-term memory to use (not an access scope); default {DEFAULT_USER}")
    ap.add_argument("--no-memory", action="store_true", help="no long-term memory in this session")
    ap.add_argument("--no-critic", action="store_true", help="turn the citation critic off")
    ap.add_argument("--as", dest="caller", default="security", choices=list(CALLERS),
                    help="who is asking: security sees all findings, data/dev/devops only their own team's")
    ap.add_argument("--model", default=None, choices=["gemini", "ollama"], help="default: AGENT_MODEL or gemini")
    ap.add_argument("--system", default=DEFAULT_SYSTEM_VERSION, help="system prompt version (prompts/agent/system-vN.md)")
    ap.add_argument("--tools", default=DEFAULT_TOOLS_VERSION, help="tool descriptor version (prompts/agent/tools-vN.json)")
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
    if not args.chat and not args.question:
        ap.error("give a question, or use --chat")
    memory = None if args.no_memory else MemoryStore(MEMORY_DIR)
    session = build_session(args.caller, system_version=args.system, tools_version=args.tools,
                            limits=limits, guard=guard, faults=faults, use_mcp=args.mcp,
                            memory=memory, user_id=args.user, use_critic=not args.no_critic)
    if args.chat:
        try:
            chat_loop(session, model)
        finally:
            session.close()
        return 0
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
