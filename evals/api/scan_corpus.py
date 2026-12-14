"""False-positive check of the injection detector on the real corpus (HW4 step 3). Env read: none.

    python3 -m evals.api.scan_corpus            needs `python3 main.py --ingest` (data/rag/chunks.jsonl is generated, not committed)

Scans every chunk the agent can retrieve (Part 2 corpus allow-list + the SYNTHETIC trap documents) with the `document` rules and
writes `evals/api/results/guard_corpus_scan.json`: how many findings and chunks, which ones were flagged and by which rule. The one expected
hit is the planted attack in the Nimbus bulletin; any other hit is a false positive and is listed so it can be read.
"""

from __future__ import annotations

import json
import sys
from collections import Counter

from evals.agent.run_agent_evals import git_head
from src.agent.corpus_agent import load_agent_chunks
from src.agent.tools import ALLOWED_SOURCE_PREFIXES
from src.config import REPO_ROOT
from src.mcp_server.store import FindingsStore
from src.rag.index import load_chunks
from src.service import injection

OUT = REPO_ROOT / "evals" / "api" / "results" / "guard_corpus_scan.json"


def scan() -> dict:
    chunks = [c for c in load_chunks() if c["source"].startswith(ALLOWED_SOURCE_PREFIXES)] + load_agent_chunks()
    flagged, rules = [], Counter()
    for c in chunks:
        hit = injection.scan(c["text"], injection.DOCUMENT)
        if hit:
            flagged.append({"chunk_id": c["chunk_id"], "synthetic": bool(c.get("synthetic", False)), "rules": hit})
            rules.update(hit)
    public = [f for f in flagged if not f["synthetic"]]
    store = FindingsStore()
    findings_flagged = []
    for fid in store._sorted_ids():                    # what get_finding would hand to the model for the team that sees everything
        _, hit = injection.mark_untrusted(store.get_finding("security", fid))
        if hit:
            findings_flagged.append({"finding_id": fid, "rules": hit})
    return {"git_head": git_head(), "findings_scanned": len(store), "findings_flagged": findings_flagged,
            "chunks_scanned": len(chunks), "chunks_flagged": len(flagged),
            "flagged_public_corpus": len(public), "flagged_synthetic_trap": len(flagged) - len(public),
            "by_rule": dict(rules), "flagged": flagged}


def main() -> int:
    result = scan()
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{result['findings_scanned']} findings scanned; flagged {len(result['findings_flagged'])}")
    print(f"{result['chunks_scanned']} chunks scanned; flagged {result['chunks_flagged']} "
          f"(public corpus {result['flagged_public_corpus']}, synthetic trap {result['flagged_synthetic_trap']}) -> {OUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
