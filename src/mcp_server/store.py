"""Read-only, team-scoped store over the committed Part 1 findings snapshot.

Data: `results/corpus/*.json` (28 files -> 79 findings). Nothing else is ever read:
no caller-supplied path, query language or file name reaches the disk.

Access model (maintainer-confirmed 2026-11-28):
  - `security` sees every finding.
  - `data` / `dev` / `devops` see only findings whose `team` is their own.
  - findings with `team=None` (no ownership evidence, CAPSTONE D6) are visible to
    `security` only: default-deny, never guess ownership.
Identity is a constructor/call argument supplied by the HOST (CLI flag or server
environment), never something a model can pass in a tool call.

Denial is explicit (`AccessDenied`) rather than "pretend it does not exist": the
assignment grades an agent that can explain WHY it cannot answer.

Honest caveat: the snapshot is committed in the public repo, so this demonstrates
enforcement at the data owner, not real confidentiality.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from src.config import REPO_ROOT
from src.mcp_server.models import (
    CALLERS,
    MAX_CVES_IN_DETAIL,
    MAX_CVES_IN_SUMMARY,
    TEAM_BY_CALLER,
    FindingDetail,
    FindingSummary,
)

DEFAULT_RESULTS_DIR = REPO_ROOT / "results" / "corpus"
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4, "unknown": 5}
_TEXT_CAP = 500  # keep tool results small: long descriptions cost tokens every step


class FindingsStoreError(Exception):
    """Base class; `code` is mapped to a trace status by the agent executor."""

    code = "failed"


class NotFound(FindingsStoreError):
    code = "not_found"


class AccessDenied(FindingsStoreError):
    code = "access_denied"


def _cap(text: str | None) -> str | None:
    if text is None:
        return None
    return text if len(text) <= _TEXT_CAP else text[: _TEXT_CAP - 1] + "…"


def check_caller(caller: str) -> str:
    c = (caller or "").strip().lower()
    if c not in CALLERS:
        raise ValueError(f"unknown caller {caller!r}; expected one of {CALLERS}")
    return c


class FindingsStore:
    def __init__(self, results_dir: Path | str = DEFAULT_RESULTS_DIR):
        self.results_dir = Path(results_dir)
        self._records: dict[str, dict] = {}
        self._hash = hashlib.sha256()
        for path in sorted(self.results_dir.glob("*.json")):
            raw = path.read_bytes()
            self._hash.update(path.name.encode() + b"\0" + raw)
            doc = json.loads(raw)
            if doc.get("status") != "ok":
                continue
            doc_id = doc["doc_id"]
            for i, f in enumerate(doc.get("findings", [])):
                self._records[f"{doc_id}:{i}"] = f

    # ---- identity / policy ---------------------------------------------------

    @staticmethod
    def visible(caller: str, finding: dict) -> bool:
        c = check_caller(caller)
        if c == "security":
            return True
        return finding.get("team") is not None and finding["team"] == TEAM_BY_CALLER[c]

    # ---- views ---------------------------------------------------------------

    @property
    def snapshot_hash(self) -> str:
        return self._hash.hexdigest()

    def __len__(self) -> int:
        return len(self._records)

    @staticmethod
    def _cves(f: dict, cap: int, prefer: str | None = None) -> list[str]:
        """First `cap` CVE ids; the CVE the caller asked about (if any) is always listed first, so
        `find_by_cve` can never hide the very id it was searched for."""
        ids = list(f.get("cve_ids", []))
        if prefer and prefer in (i.upper() for i in ids):
            ids.sort(key=lambda i: i.upper() != prefer)
        return ids[:cap]

    @staticmethod
    def _summary(fid: str, f: dict, cap: int = MAX_CVES_IN_SUMMARY, prefer: str | None = None) -> FindingSummary:
        repos = [a["repository"] for a in f.get("affected_assets", []) if a.get("repository")]
        return FindingSummary(
            finding_id=fid, title=f["title"], severity=f["severity"], status=f["status"],
            finding_type=f["finding_type"], team=f.get("team"),
            cve_ids=FindingsStore._cves(f, cap, prefer), cve_count=len(f.get("cve_ids", [])),
            repositories=repos,
        )

    @staticmethod
    def _detail(fid: str, f: dict) -> FindingDetail:
        base = FindingsStore._summary(fid, f, cap=MAX_CVES_IN_DETAIL).model_dump()
        return FindingDetail(
            **base, source=f["source"], source_record_id=f.get("source_record_id"),
            severity_raw=f.get("severity_raw"), status_raw=f.get("status_raw"),
            description=_cap(f.get("description")), evidence=_cap(f.get("evidence")),
            extraction_notes=_cap(f.get("extraction_notes")),
            affected_assets=list(f.get("affected_assets", [])),
        )

    def _sorted_ids(self) -> list[str]:
        return sorted(
            self._records,
            key=lambda i: (_SEVERITY_RANK.get(self._records[i]["severity"], 9), i),
        )

    # ---- queries -------------------------------------------------------------

    def list_findings(self, caller: str, severity: str | None = None, status: str | None = None,
             finding_type: str | None = None, limit: int = 10) -> dict:
        check_caller(caller)
        matching_visible: list[str] = []
        hidden = 0
        for fid in self._sorted_ids():
            f = self._records[fid]
            if severity and f["severity"] != severity:
                continue
            if status and f["status"] != status:
                continue
            if finding_type and f["finding_type"] != finding_type:
                continue
            if self.visible(caller, f):
                matching_visible.append(fid)
            else:
                hidden += 1
        page = matching_visible[:limit]
        return {
            "findings": [self._summary(i, self._records[i]).model_dump() for i in page],
            "returned": len(page),
            "matching_visible": len(matching_visible),
            "hidden_by_policy": hidden,
        }

    def get_finding(self, caller: str, finding_id: str) -> dict:
        check_caller(caller)
        f = self._records.get(finding_id)
        if f is None:
            raise NotFound(f"no finding with id {finding_id!r}")
        if not self.visible(caller, f):
            raise AccessDenied(
                f"finding {finding_id!r} exists but is not visible to the "
                f"'{caller.lower()}' caller (access policy: own team only)"
            )
        return {"finding": self._detail(finding_id, f).model_dump()}

    def find_by_cve(self, caller: str, cve_id: str) -> dict:
        check_caller(caller)
        want = cve_id.upper()
        visible, hidden = [], 0
        for fid in self._sorted_ids():
            f = self._records[fid]
            if want in (c.upper() for c in f.get("cve_ids", [])):
                if self.visible(caller, f):
                    visible.append(self._summary(fid, f, prefer=want).model_dump())
                else:
                    hidden += 1
        return {"cve_id": want, "findings": visible, "hidden_by_policy": hidden}
