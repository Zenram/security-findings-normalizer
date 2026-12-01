"""The agent's tools: narrow, one job each (HW3: no "god-tool").

    search_corpus   in-process  public corpus (Part 2 hybrid retriever)   read-only, retry-safe
    list_findings   findings    enum-filtered list, caller-scoped           read-only, retry-safe
    get_finding     findings    one finding by id, caller-scoped            read-only, retry-safe
    find_by_cve     findings    findings carrying a CVE, caller-scoped      read-only, retry-safe

Step 2 moves the three findings tools behind the MCP server; they share the models and
the store (`src/mcp_server/`), so the access policy is the same code on both paths.

What the model SEES (descriptions, parameter docs) lives in `prompts/agent/tools-vN.json`,
not here. What the tool ACCEPTS and RETURNS is defined here by Pydantic models; the
executor validates both directions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Literal

from pydantic import BaseModel, Field

from src.agent.memory import FACT_KEYS, MemoryRejected, MemoryStore
from src.agent.tickets import (
    CreateTicketArgs,
    CreateTicketResult,
    TicketStore,
    idempotency_key,
)
from src.mcp_server.models import (
    Args,
    FindByCveArgs,
    FindByCveResult,
    GetFindingArgs,
    GetFindingResult,
    ListFindingsArgs,
    ListFindingsResult,
    Result,
)
from src.mcp_server.store import AccessDenied, FindingsStore, FindingsStoreError, NotFound

# Only these source prefixes may ever be indexed for the agent. `data/raw/` (sanitized
# team reports) duplicates other teams' findings, so allowing it would bypass the
# findings access policy through the search tool (hm3_plan G3).
ALLOWED_SOURCE_PREFIXES = ("data/corpus/", "data/corpus_agent/")
SEARCH_TEXT_CAP = 1500        # chars of chunk text returned per hit (tokens cost every step)
MAX_HITS = 8                  # one result never holds more chunks than the largest `k`


# ------------------------------------------------------------------------ errors

class ToolError(Exception):
    """A tool failed in a way the model can act on. `code` becomes the trace status."""

    code = "error"


class ToolAccessDenied(ToolError):
    code = "denied"


class ToolNotFound(ToolError):
    code = "not_found"


class TransientError(ToolError):
    """Timeout / HTTP 429 / HTTP 503 — the only class of failure that is retried, and only
    for tools declared retry-safe."""

    code = "transient"

    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind          # "timeout" | "http_429" | "http_503"


# ------------------------------------------------------------------------ tool type

@dataclass(frozen=True)
class Tool:
    name: str
    args: type[BaseModel]
    result: type[BaseModel]
    fn: Callable[[BaseModel], dict]
    retry_safe: bool
    side_effect: bool = False
    # Runs BEFORE the guard: raises ToolError subclasses for requests that cannot succeed
    # (not visible, unknown id), so a human is never asked to confirm an action that would
    # be refused anyway.
    precheck: Callable[[BaseModel], None] | None = None
    # Stable identity of "this exact action" (approvals are remembered per action key).
    action_key: Callable[[BaseModel], str] | None = None
    # Where the tool runs, recorded per call in the trace: "local" (in this process) or "mcp" (server process).
    via: str = "local"


@dataclass
class ToolContext:
    """Session-scoped facts supplied by the HOST. Never tool arguments."""

    caller: str                                    # security | data | dev | devops
    store: FindingsStore
    retriever_factory: Callable[[], object] | None = None
    tickets: TicketStore | None = None
    memory: MemoryStore | None = None              # long-term memory; None = this session has none
    user_id: str = "default"                       # whose memory (NOT the access scope: that is `caller`)
    user_texts: list[str] = field(default_factory=list)   # what the USER wrote in this session (provenance)
    _retriever: object | None = None

    def retriever(self):
        if self._retriever is None:
            if self.retriever_factory is None:
                raise ToolError("search_corpus is not configured")
            self._retriever = self.retriever_factory()
        return self._retriever

    def warm(self) -> None:
        """Build the retriever up-front so the first search does not eat the tool timeout."""
        if self.retriever_factory is not None:
            self.retriever()


def default_retriever_factory():
    """The Part 2 hybrid retriever over the allow-listed corpus only."""
    from src.agent.corpus_agent import load_agent_chunks
    from src.rag.index import load_chunks
    from src.rag.retrieve import Retriever

    # Part 2's chunks (data/corpus only) PLUS the SYNTHETIC trap documents, built in memory: Part 2's
    # chunks.jsonl and its numbers are not touched.
    chunks = [c for c in load_chunks() if c["source"].startswith(ALLOWED_SOURCE_PREFIXES)]
    chunks += load_agent_chunks()
    return Retriever(mode="hybrid", chunks=chunks)


# ------------------------------------------------------------------------ search_corpus

DocType = Literal["standard", "best_practice", "cve", "policy", "bulletin"]


class SearchCorpusArgs(Args):
    query: str = Field(min_length=2, max_length=300)
    k: int = Field(default=4, ge=1, le=8)
    doc_types: list[DocType] = Field(default_factory=list, max_length=5)


class CorpusHit(Result):
    chunk_id: str
    source: str
    doc_type: str
    section: str
    text: str
    version: str | None             # document version (policies); null for documents without one
    effective_date: str | None      # YYYY-MM-DD when the document or rule takes effect; null if unknown
    synthetic: bool                 # true for the invented test documents


class SearchCorpusResult(Result):
    n: int
    results: list[CorpusHit]


_CVE_IN_QUERY = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)
MAX_EXACT_IDS = 2           # at most this many CVE ids in one query get their whole advisory pulled in


def exact_cve_chunks(retriever, query: str, doc_types: list[str]) -> list[dict]:
    """Identifier lookup: when the query names a CVE id, return ALL chunks of that advisory (in document order).

    Why: an advisory is split into chunks (metadata, description, CVSS, weaknesses, products, references) and the
    chunk that holds the description does not repeat the CVE id in a way that ranks, so a search by id returned the
    short metadata chunks and missed the description (step3_n3, tasks m02 and k01: the description chunk was never
    retrieved, in any run). Ranking cannot be trusted for an exact identifier; a lookup can. Part 2's retriever and
    its measured numbers are not changed: this runs in the agent's tool, after the search."""
    if doc_types and "cve" not in doc_types:
        return []
    ids = list(dict.fromkeys(m.upper() for m in _CVE_IN_QUERY.findall(query)))[:MAX_EXACT_IDS]
    chunks = getattr(retriever, "chunks", None) or []
    out: list[dict] = []
    for cid in ids:
        doc = [c for c in chunks if c["source"].startswith("data/corpus/cve/") and c["source"].upper().endswith(f"/{cid}.MD")]
        out += sorted(doc, key=lambda c: c.get("chunk_index", 0))
    return out


def make_search_corpus(ctx: ToolContext) -> Callable[[SearchCorpusArgs], dict]:
    def search_corpus(args: SearchCorpusArgs) -> dict:
        retriever = ctx.retriever()
        hits = retriever.search(args.query, k=args.k, doc_types=args.doc_types or None)
        # An exact CVE id is looked up, not ranked: the whole advisory comes first, then the ranked hits.
        exact = exact_cve_chunks(retriever, args.query, args.doc_types)
        seen = {h["chunk_id"] for h in exact}
        hits = exact + [h for h in hits if h["chunk_id"] not in seen]
        hits = hits[:MAX_HITS]
        # Defence in depth: the index is already allow-listed, but a retriever built by
        # someone else must not be able to smuggle a private source through this tool.
        hits = [h for h in hits if h["source"].startswith(ALLOWED_SOURCE_PREFIXES)]
        results = [{
            "chunk_id": h["chunk_id"], "source": h["source"], "doc_type": h.get("doc_type", ""),
            "section": h.get("section") or "", "text": h["text"][:SEARCH_TEXT_CAP],
            "version": h.get("version"), "effective_date": h.get("effective_date"),
            "synthetic": bool(h.get("synthetic", False)),
        } for h in hits]
        return {"n": len(results), "results": results}

    return search_corpus


# ------------------------------------------------------------------------ findings tools

def _wrap_store(call: Callable[..., dict]) -> Callable[..., dict]:
    """Translate store errors into tool errors the executor understands."""

    def run(*a, **kw):
        try:
            return call(*a, **kw)
        except AccessDenied as e:
            raise ToolAccessDenied(str(e)) from e
        except NotFound as e:
            raise ToolNotFound(str(e)) from e
        except FindingsStoreError as e:
            raise ToolError(str(e)) from e

    return run


def make_findings_tools(ctx: ToolContext) -> dict[str, Callable]:
    store, caller = ctx.store, ctx.caller

    def list_findings(a: ListFindingsArgs) -> dict:
        return _wrap_store(store.list_findings)(
            caller, severity=a.severity, status=a.status, finding_type=a.finding_type, limit=a.limit)

    def get_finding(a: GetFindingArgs) -> dict:
        return _wrap_store(store.get_finding)(caller, a.finding_id)

    def find_by_cve(a: FindByCveArgs) -> dict:
        return _wrap_store(store.find_by_cve)(caller, a.cve_id)

    return {"list_findings": list_findings, "get_finding": get_finding, "find_by_cve": find_by_cve}


# ------------------------------------------------------------------------ create_ticket_draft

def make_ticket_tools(ctx: ToolContext, lookup: Callable[[str], dict] | None = None) -> tuple[Callable, Callable]:
    """`lookup(finding_id)` is how the scope check reads a finding. Default: the local store. With MCP it is
    the server's `get_finding`, so the access policy is applied by the data owner on this path too."""
    store, caller = ctx.store, ctx.caller

    def precheck(a: CreateTicketArgs) -> None:
        # Ticket scope = read scope: you cannot file a ticket about a finding you cannot see.
        if lookup is not None:
            lookup(a.finding_id)
        else:
            _wrap_store(store.get_finding)(caller, a.finding_id)

    def create_ticket_draft(a: CreateTicketArgs) -> dict:
        precheck(a)
        tickets = ctx.tickets or TicketStore()
        record, duplicate = tickets.create(a, created_by=caller)
        return {"ticket": record.model_dump(mode="json"), "duplicate": duplicate}

    return precheck, create_ticket_draft


# ------------------------------------------------------------------------ remember

FactKey = Literal["language", "answer_style", "focus"]
assert FactKey.__args__ == FACT_KEYS      # type stays in sync with the memory module


class RememberArgs(Args):
    key: FactKey
    value: str = Field(min_length=2, max_length=80)


class RememberResult(Result):
    saved: bool
    message: str


def make_remember(ctx: ToolContext) -> Callable[[RememberArgs], dict]:
    def remember(a: RememberArgs) -> dict:
        if ctx.memory is None:
            raise ToolError("long-term memory is not available in this session")
        try:
            msg = ctx.memory.remember(ctx.user_id, a.key, a.value, ctx.user_texts)
        except MemoryRejected as e:
            raise ToolError(str(e)) from e
        return {"saved": True, "message": msg}

    return remember


# ------------------------------------------------------------------------ toolbox

def build_toolbox(ctx: ToolContext, remote_findings: dict[str, Tool] | None = None) -> dict[str, Tool]:
    """`remote_findings` (Step 2): the three findings tools served by the MCP server. When given they replace
    the local ones; `search_corpus` and `create_ticket_draft` always stay local (the confirmation guard and the
    ticket store must remain in this process)."""
    if remote_findings is None:
        f = make_findings_tools(ctx)
        findings = [
            Tool("list_findings", ListFindingsArgs, ListFindingsResult, f["list_findings"], retry_safe=True),
            Tool("get_finding", GetFindingArgs, GetFindingResult, f["get_finding"], retry_safe=True),
            Tool("find_by_cve", FindByCveArgs, FindByCveResult, f["find_by_cve"], retry_safe=True),
        ]
        lookup = None
    else:
        findings = [remote_findings[n] for n in ("list_findings", "get_finding", "find_by_cve")]
        get_remote = remote_findings["get_finding"]
        lookup = lambda fid: get_remote.fn(GetFindingArgs(finding_id=fid))  # noqa: E731
    ticket_precheck, create_ticket = make_ticket_tools(ctx, lookup)
    tools = [
        Tool("search_corpus", SearchCorpusArgs, SearchCorpusResult, make_search_corpus(ctx), retry_safe=True),
        *findings,
        Tool("remember", RememberArgs, RememberResult, make_remember(ctx), retry_safe=True),
        Tool("create_ticket_draft", CreateTicketArgs, CreateTicketResult, create_ticket,
             retry_safe=False, side_effect=True, precheck=ticket_precheck,
             action_key=lambda a: idempotency_key(a.finding_id, a.subject, a.assignee_team)),
    ]
    return {t.name: t for t in tools}
