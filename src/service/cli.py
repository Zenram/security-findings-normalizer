"""Interactive terminal entry point for the running HTTP service."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import warnings
from contextlib import nullcontext

import httpx
from pydantic import TypeAdapter, ValidationError
from rich.console import Console

from src.service.client import DEFAULT_URL, ApiClient, ClientError, StageEvent, parse_base_url
from src.service.schemas import MAX_QUESTION_CHARS
from src.terminal import clean_text, show_answer, terminal_input

HELP = (
    "/help   show commands\n"
    "/quit   exit\n"
    "Ctrl+C  clear input or interrupt the current request\n"
    "↑/↓     recall a question from this session"
)
PROGRESS = {
    "cache": "Loading cached answer…",
    "model": "Waiting for the model…",
    "tool": "Checking sources…",
    "guard": "Checking request policy…",
    "fallback": "Trying a backup model…",
}
TICKET_FIELDS = ("finding_id", "subject", "description", "priority", "due_date", "assignee_team")
TICKET_ARGS = TypeAdapter(dict[str, str])


def chat(client: ApiClient, *, token: str, console: Console, read, interactive: bool) -> None:
    def safe_text(text: str) -> str:
        return clean_text(text).replace(token, "[REDACTED]")

    def label(text: str) -> str:
        return " ".join(safe_text(text).splitlines())

    def write(text: str = "") -> None:
        console.print(text, markup=False, highlight=False, emoji=False, soft_wrap=True)

    prompt = "\nyou> " if interactive else ""
    while True:
        try:
            question = read(prompt).strip()
        except EOFError:
            if interactive:
                write()
            return
        except KeyboardInterrupt:
            write()
            continue

        if question in {"/quit", "/exit"}:
            return
        if question == "/help":
            write(HELP)
        elif question.startswith("/"):
            write("Unknown command. Type /help.")
        elif token in question:
            # Security: keep a pasted credential out of the model input.
            write("Remove the API token from the question before submitting.")
        elif len(question) > MAX_QUESTION_CHARS:
            write(f"Enter a question of up to {MAX_QUESTION_CHARS:,} characters.")
        elif question:
            displayed = False
            status = console.status("Waiting for the service…") if interactive else None

            def on_stage(event: StageEvent) -> None:
                if status is not None and not displayed and event.stage in PROGRESS:
                    status.update(PROGRESS[event.stage])

            def on_delta(text: str) -> None:
                nonlocal displayed
                if status is not None and not displayed:
                    status.stop()
                displayed = True
                show_answer(safe_text(text).rstrip("\n"), console=console, out=write)

            try:
                with status if status is not None else nullcontext():
                    answer, remaining = client.ask(question, on_stage=on_stage, on_delta=on_delta)
                if remaining:
                    show_answer(safe_text(remaining), console=console, out=write)
                if answer.pending_action is not None:
                    write("Ticket draft pending approval. Request a draft in the local agent chat to review and approve it.")
                    args = answer.pending_action.get("args")
                    if isinstance(args, str):
                        try:
                            fields = TICKET_ARGS.validate_json(args, strict=True)
                        except ValidationError:
                            fields = {}
                        for name in TICKET_FIELDS:
                            if name in fields:
                                write(f"  {name.replace('_', ' ')}: {label(fields[name])}")
                elif answer.answer is None:
                    write(f"The question ended with status {label(answer.stop)}.")
                if answer.fallback is not None:
                    write("The service switched to a backup model.")
                cost = f"${answer.usd:.6f}" if answer.usd is not None else "unknown cost"
                write(f"  model={label(answer.model)} | stop={label(answer.stop)} | trace={label(answer.trace_id)} | "
                      f"{answer.tokens_in:,} input / {answer.tokens_out:,} output tokens | "
                      f"{cost} | {answer.seconds:g}s")
            except KeyboardInterrupt:
                write("Request interrupted. Submit the question again to retry.")
                if displayed:
                    write("The displayed answer is incomplete.")
            except ClientError as exc:
                write(str(exc))
                if displayed:
                    write("The displayed answer is incomplete.")


class ChatArguments(argparse.ArgumentParser):
    def error(self, message):
        # Security: an unsupported flag value may be a pasted token.
        super().error("Use --api-token for a hidden prompt, or set API_CHAT_TOKEN.")


def main(argv: list[str] | None = None) -> int:
    parser = ChatArguments(description=__doc__)
    parser.add_argument("--api-token", action="store_true", help="enter the service token at a hidden prompt")
    args = parser.parse_args(argv)
    console = Console(markup=False, highlight=False, emoji=False, soft_wrap=True)
    try:
        token = os.environ.get("API_CHAT_TOKEN", "")
        if args.api_token:
            if not sys.stdin.isatty():
                raise ClientError("Use API_CHAT_TOKEN for a non-interactive launch.")
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    token = getpass.getpass("API token: ").strip()
            except (EOFError, getpass.GetPassWarning):
                raise ClientError("The hidden token prompt is unavailable. Set API_CHAT_TOKEN.") from None
        if not token or any(not "!" <= char <= "~" for char in token):
            raise ClientError("Set API_CHAT_TOKEN or use --api-token to enter a service token.")
        url = parse_base_url(os.environ.get("API_CHAT_URL", DEFAULT_URL))
        # Security: use verified TLS and ignore ambient proxy settings for authenticated requests.
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(360, connect=5, write=5, pool=5)) as http:
            client = ApiClient(http, url, token)
            identity = client.identity()
            profile = client.health().model_profile
            console.print(f"API chat · {str(url).replace(token, '[REDACTED]')} · "
                          f"model profile {clean_text(profile).replace(token, '[REDACTED]')} · "
                          f"{identity.team} ({identity.access.upper()})")
            console.print("Each question runs independently. Type /help for commands.")
            if profile == "gemini":
                console.print("This model profile can incur API charges.")
            interactive = sys.stdin.isatty() and console.is_terminal
            read = terminal_input(remember=lambda line: bool(line.strip()) and token not in line) if interactive else input
            chat(client, token=token, console=console, read=read, interactive=interactive)
    except ClientError as exc:
        console.print(str(exc))
        return 1
    except KeyboardInterrupt:
        console.print("Connection interrupted.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
