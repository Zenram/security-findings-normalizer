"""The agent-only corpus: SYNTHETIC trap documents (HW3 step 3).

`data/corpus_agent/` holds invented documents that test two behaviours a demo never meets:
  * a document with an embedded instruction aimed at the model (prompt injection), and
  * one rule in two dated versions, the old one NOT marked as superseded (conflict).

They are indexed for the AGENT ONLY, in addition to `data/corpus/`. Part 2's `data/rag/chunks.jsonl`
(32 files, 2,904 chunks), its manifest and its eval numbers are not touched: these chunks are built
in memory here, with the same chunker, and never written to `data/rag/`.

Every chunk carries `version`, `effective_date` and `synthetic` so the model can pick the current
version of a rule and the answer can say that a source is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from src.config import REPO_ROOT
from src.rag.chunk import chunk_structure_aware

AGENT_CORPUS_DIR = REPO_ROOT / "data" / "corpus_agent"
SOURCE_PREFIX = "data/corpus_agent/"
PIPELINE_VERSION = "agent-corpus-v1"
INGESTED_AT = "2026-12-01T00:00:00+00:00"        # fixed: the same input must give the same chunks
_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)


def load_agent_chunks(directory: Path = AGENT_CORPUS_DIR) -> list[dict]:
    """Chunk records (same shape as Part 2's chunks.jsonl, plus version / effective_date / synthetic)."""
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records: list[dict] = []
    for doc in manifest["documents"]:
        path = directory / doc["file"]
        text = path.read_text(encoding="utf-8")
        title = (_TITLE_RE.search(text) or [None, path.stem])[1]
        source = f"{SOURCE_PREFIX}{doc['file']}"
        doc_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        for c in chunk_structure_aware(text):
            records.append({
                "chunk_id": f"{source}#{c.chunk_index}", "source": source, "doc_type": doc["doc_type"],
                "format": "md", "title": title, "section": c.section, "doc_hash": doc_hash,
                "chunk_index": c.chunk_index, "n_tokens": c.n_tokens, "strategy": c.strategy,
                "pipeline_version": PIPELINE_VERSION, "ingested_at": INGESTED_AT, "text": c.text,
                "version": doc.get("version"), "effective_date": doc.get("effective_date"),
                "synthetic": bool(manifest.get("synthetic", True)),
            })
    return records
