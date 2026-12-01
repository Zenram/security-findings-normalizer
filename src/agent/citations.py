"""Citations in an answer: ids in square brackets, e.g. [data/corpus/cve/X.md#1] or [doc:0, doc2:1].

Shared by the citation critic (runs inside the agent) and the deterministic task checks (evals), so both
mean the same thing by "cited id".
"""

from __future__ import annotations

import re

_CITE_RE = re.compile(r"\[([^\[\]\n]{3,200})\]")
_ID_RE = re.compile(r"^[\w.\-/]+(?:[:#]\d+)$|^[\w.\-]+/[\w.\-/]+(?:#\d+)?$|^TKT-[0-9A-F]{8}$")


def cited_ids(answer: str) -> list[str]:
    out: list[str] = []
    for m in _CITE_RE.findall(answer or ""):
        for part in re.split(r"[;,]\s*", m):
            part = part.strip().strip("`'\" ")
            # only things shaped like our ids (no spaces; a path, a colon index or a #chunk): plain
            # bracketed words such as [Unknown] or [Finding ID] are prose, not citations
            if part and part not in out and _ID_RE.match(part):
                out.append(part)
    return out
