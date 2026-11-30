"""Simulated ticket drafts: the agent's one side effect (hm3_plan AD5).

No Jira, no network: a ticket is a JSON file in a separate directory, one sub dir per
team, `outbox/tickets/<team>/<idempotency-key>.json`. Every ticket has the SAME strict
structure (`TicketRecord`): the model supplies the content fields, the system adds the
bookkeeping fields.

Idempotency: the key is a hash of finding_id + normalized subject + assignee_team. The
file is published atomically and exclusively (write temp file, then `os.link`, which fails
if the target exists), so a second request with the same key can never write a second file, even under a retry race or after a call that committed
and then timed out. The second request returns the existing ticket with `duplicate=True`.
Priority, description and deadline are NOT part of the key on purpose: changing only
those must not open a second ticket for the same finding.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field, field_validator

from src.agent.config import today
from src.config import REPO_ROOT
from src.mcp_server.models import FINDING_ID_RE, Args, Result

DEFAULT_OUTBOX = REPO_ROOT / "outbox" / "tickets"
Priority = Literal["low", "medium", "high", "critical"]
Team = Literal["Data", "Dev", "DevOps"]
MAX_DEADLINE_DAYS = 365


def normalize_subject(subject: str) -> str:
    return re.sub(r"\s+", " ", subject.strip().lower())


def idempotency_key(finding_id: str, subject: str, assignee_team: str) -> str:
    raw = "\x1f".join([finding_id, normalize_subject(subject), assignee_team])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


class CreateTicketArgs(Args):
    """What the model must supply. ALL fields are required: a missing one is a validation
    error that the model must resolve by asking the user, never by guessing."""

    finding_id: str = Field(pattern=FINDING_ID_RE.pattern)
    subject: str = Field(min_length=5, max_length=120)
    description: str = Field(min_length=10, max_length=1000)
    priority: Priority
    due_date: date
    assignee_team: Team

    @field_validator("due_date")
    @classmethod
    def _deadline_is_sane(cls, v: date) -> date:
        now = date.fromisoformat(today())
        if v < now:
            raise ValueError(f"must not be in the past (today is {now.isoformat()})")
        if v > now + timedelta(days=MAX_DEADLINE_DAYS):
            raise ValueError(f"must be within {MAX_DEADLINE_DAYS} days of today ({now.isoformat()})")
        return v


class TicketRecord(Result):
    """The one ticket structure, as stored on disk and returned to the model."""

    model_config = ConfigDict(extra="forbid")

    ticket_id: str
    idempotency_key: str
    status: Literal["draft"]
    created_on: str
    created_by: str                     # persona that asked (security | data | dev | devops)
    finding_id: str
    subject: str
    description: str
    priority: Priority
    due_date: str                       # YYYY-MM-DD
    assignee_team: Team


class CreateTicketResult(Result):
    ticket: TicketRecord
    duplicate: bool


class TicketStore:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root or os.environ.get("AGENT_OUTBOX") or DEFAULT_OUTBOX)

    def _path(self, team: str, key: str) -> Path:
        return self.root / team / f"{key}.json"

    def create(self, args: CreateTicketArgs, created_by: str) -> tuple[TicketRecord, bool]:
        key = idempotency_key(args.finding_id, args.subject, args.assignee_team)
        record = TicketRecord(
            ticket_id=f"TKT-{key[:8].upper()}", idempotency_key=key, status="draft",
            created_on=today(), created_by=created_by, finding_id=args.finding_id,
            subject=args.subject.strip(), description=args.description.strip(),
            priority=args.priority, due_date=args.due_date.isoformat(), assignee_team=args.assignee_team,
        )
        path = self._path(args.assignee_team, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write the complete file under a temp name, then PUBLISH it with os.link: link fails if
        # the target exists (exclusive, atomic) and a reader can never see a half written ticket.
        # (A plain O_EXCL create was exclusive too, but a losing thread could read the winner's
        # still empty file; caught by test_concurrent_identical_requests_create_exactly_one_ticket.)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(record.model_dump_json(indent=1), encoding="utf-8")
        try:
            os.link(tmp, path)
        except FileExistsError:
            return TicketRecord.model_validate_json(path.read_text(encoding="utf-8")), True
        finally:
            tmp.unlink(missing_ok=True)
        return record, False

    def all(self) -> list[TicketRecord]:
        if not self.root.exists():
            return []
        return [TicketRecord.model_validate(json.loads(p.read_text(encoding="utf-8")))
                for p in sorted(self.root.glob("*/*.json"))]

    def count(self) -> int:
        return len(self.all())
