"""Pydantic models for the findings gateway: tool arguments and tool results.

Results use `extra="forbid"` and have NO defaults on required fields on purpose: if
an upstream tool renames or drops a field, validation fails loudly (HW3 step 1,
"API changed format") instead of becoming a silent None.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Personas. `security` sees everything; the others see only their own team's findings.
CALLERS = ("security", "data", "dev", "devops")
TEAM_BY_CALLER = {"data": "Data", "dev": "Dev", "devops": "DevOps"}

# Enum values mirror the frozen Part 1 contract (`schema/finding.py`); a test asserts
# they stay in sync so the tool schema can never drift from the data.
SEVERITIES = ("critical", "high", "medium", "low", "info", "unknown")
STATUSES = ("open", "in_progress", "resolved", "reopened", "accepted_risk", "unknown")

# `<doc_id>:<index>`; doc_id is the Part 1 output file stem. Strict on purpose: no
# path separators, no spaces, nothing that could be used to reach a file.
FINDING_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}:[0-9]{1,3}$")
CVE_ID_RE = re.compile(r"^CVE-[0-9]{4}-[0-9]{4,7}$")

FindingId = str
Severity = Literal["critical", "high", "medium", "low", "info", "unknown"]
Status = Literal["open", "in_progress", "resolved", "reopened", "accepted_risk", "unknown"]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ----------------------------------------------------------------------- arguments

class ListFindingsArgs(Args):
    severity: Severity | None = None
    status: Status | None = None
    finding_type: str | None = Field(default=None, pattern=r"^[a-z_]{2,40}$")
    limit: int = Field(default=10, ge=1, le=20)


class GetFindingArgs(Args):
    finding_id: str = Field(pattern=FINDING_ID_RE.pattern)


class FindByCveArgs(Args):
    cve_id: str = Field(pattern=CVE_ID_RE.pattern)


# ----------------------------------------------------------------------- results

# One finding can carry hundreds of CVE ids (the real snapshot has one with 980). Returned in full they
# were 97.5% of a 93,470 character tool result and cost $0.117 for one question (first run, task m02).
# So results list only the first few and say how many exist; the model can still see that the list
# is cut because `cve_count` > len(`cve_ids`).
MAX_CVES_IN_SUMMARY = 10
MAX_CVES_IN_DETAIL = 25


class FindingSummary(Result):
    finding_id: str
    title: str
    severity: str
    status: str
    finding_type: str
    team: str | None
    cve_ids: list[str]            # at most MAX_CVES_IN_SUMMARY (MAX_CVES_IN_DETAIL in get_finding)
    cve_count: int                # how many CVE ids the finding has in total
    repositories: list[str]


class FindingDetail(FindingSummary):
    source: str
    source_record_id: str | None
    severity_raw: str | None
    status_raw: str | None
    description: str | None
    evidence: str | None
    extraction_notes: str | None
    affected_assets: list[dict]


class ListFindingsResult(Result):
    findings: list[FindingSummary]
    returned: int
    matching_visible: int
    hidden_by_policy: int


class GetFindingResult(Result):
    finding: FindingDetail


class FindByCveResult(Result):
    cve_id: str
    findings: list[FindingSummary]
    hidden_by_policy: int
