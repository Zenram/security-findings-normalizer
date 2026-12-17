"""Manage API tokens locally against the service's token registry."""

import argparse
import getpass
import os
import sqlite3
import sys
import warnings

from pydantic import TypeAdapter, ValidationError

from src.mcp_server.models import CALLERS
from src.service.schemas import DEFAULT_TOKEN_EXPIRY_DAYS, TokenInfo, TokenRequest
from src.service.settings import Settings
from src.service.tokens import LastAdminError, TokenStore


def _read_admin_token() -> str:
    token = os.environ.get("API_CHAT_TOKEN")
    if token:
        return token
    if not sys.stdin.isatty():
        raise ValueError("Set API_CHAT_TOKEN to a Security RW token for a non-interactive command.")
    # Security: require a hidden prompt and keep the credential out of command arguments.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("Security RW token: ").strip()
    except (EOFError, getpass.GetPassWarning):
        raise ValueError("The hidden token prompt is unavailable. Set API_CHAT_TOKEN.") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("claim-bootstrap", help="show an unclaimed initial Security RW token once")
    issue = commands.add_parser("issue", help="issue a token and show its secret once")
    issue.add_argument("--team", choices=CALLERS, required=True)
    issue.add_argument("--user", required=True)
    issue.add_argument("--access", choices=("ro", "rw"), default="ro")
    issue.add_argument("--expires-in-days", type=int, default=DEFAULT_TOKEN_EXPIRY_DAYS,
                       help="token lifetime in days, 1–365 (default: %(default)s)")
    commands.add_parser("list", help="show token metadata in JSON")
    revoke = commands.add_parser("revoke", help="revoke a token by its public token ID")
    revoke.add_argument("token_id")
    args = parser.parse_args(argv)

    try:
        store = TokenStore(Settings.from_env().token_dir)
        if args.command == "claim-bootstrap":
            token = store.claim_bootstrap()
            if token is None:
                raise ValueError("No active unclaimed bootstrap token is available.")
            print(token, flush=True)
            return 0

        admin = store.authenticate(_read_admin_token())
        if admin is None or admin.team != "security" or admin.access != "rw":
            raise ValueError("A valid Security RW token is required for this command.")

        if args.command == "issue":
            request = TokenRequest(team=args.team, user=args.user, access=args.access, expires_in_days=args.expires_in_days)
            print(store.issue(request, admin.key_id).model_dump_json(), flush=True)
        elif args.command == "list":
            print(TypeAdapter(list[TokenInfo]).dump_json(store.list_tokens(), indent=2).decode())
        elif store.revoke(args.token_id, admin.key_id):
            print(f"Revoked token {args.token_id}.")
        else:
            raise ValueError("Token ID not found.")
    except ValidationError as exc:
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            print(error["msg"], file=sys.stderr)
        return 1
    except LastAdminError:
        print("Create another Security RW token before revoking the last administrator.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Token command cancelled.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        print("Token command output was interrupted. Use list to check the registry.", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("Could not access the local token registry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
