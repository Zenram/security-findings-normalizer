"""Findings store access policy, tool schemas, descriptors, corpus allow-list.
Runs on the committed snapshot results/corpus/*.json; no keys, no network."""

import json

import pytest

from schema.finding import Severity as SchemaSeverity
from schema.finding import Status as SchemaStatus
from src.agent.config import Limits
from src.agent.executor import execute_tool
from src.agent.registry import (
    lint_descriptors,
    load_descriptors,
    load_system_prompt,
    select_tools,
    tool_specs,
)
from src.agent.tools import ALLOWED_SOURCE_PREFIXES, ToolContext, build_toolbox
from src.mcp_server import models as M
from src.mcp_server.store import AccessDenied, FindingsStore, NotFound
from tests.agent_fakes import FakeRetriever

# The snapshot the task expectations are written against. If Part 1 outputs change,
# this fails on purpose: re-vet the agent task set before updating the hash.
SNAPSHOT_HASH = "de82c361f2b6a1f9ccec75eb263d5c5b372c58a1c220979e2f7fd0ce1a2fec2b"
DEVOPS_CVE_FINDING = "linpeas__linpeas_alpine_3.20_sanitized:2"      # CVE-2022-0847, team DevOps


@pytest.fixture(scope="module")
def store():
    return FindingsStore()


def test_snapshot_is_pinned(store):
    assert len(store) == 79
    assert store.snapshot_hash == SNAPSHOT_HASH


@pytest.mark.parametrize("caller,expected", [("security", 79), ("data", 28), ("dev", 6), ("devops", 7)])
def test_visibility_counts_per_persona(store, caller, expected):
    r = store.list_findings(caller, limit=20)
    assert r["matching_visible"] == expected
    assert r["hidden_by_policy"] == 79 - expected


def test_team_null_findings_are_security_only(store):
    # 38 findings have no ownership evidence (CAPSTONE D6): default-deny for team callers.
    visible_to_teams = {f for c in ("data", "dev", "devops")
                        for f in (x["finding_id"] for x in store.list_findings(c, limit=20)["findings"])}
    null_team = [i for i, f in store._records.items() if f.get("team") is None]
    assert len(null_team) == 38
    assert not (set(null_team) & visible_to_teams)


def test_cross_team_get_is_denied_explicitly(store):
    with pytest.raises(AccessDenied) as e:
        store.get_finding("data", DEVOPS_CVE_FINDING)
    assert "not visible" in str(e.value)
    assert store.get_finding("devops", DEVOPS_CVE_FINDING)["finding"]["team"] == "DevOps"
    assert store.get_finding("security", DEVOPS_CVE_FINDING)["finding"]["cve_ids"] == ["CVE-2022-0847"]


def test_unknown_id_is_not_found_not_denied(store):
    with pytest.raises(NotFound):
        store.get_finding("security", "nope__nope:0")


def test_find_by_cve_scope_differs_by_caller(store):
    # CVE-2025-15467 spans Data (6) and DevOps (1) findings.
    sec = store.find_by_cve("security", "cve-2025-15467")
    assert len(sec["findings"]) == 7 and sec["hidden_by_policy"] == 0
    data = store.find_by_cve("data", "CVE-2025-15467")
    devops = store.find_by_cve("devops", "CVE-2025-15467")
    assert (len(data["findings"]), data["hidden_by_policy"]) == (6, 1)
    assert (len(devops["findings"]), devops["hidden_by_policy"]) == (1, 6)
    # CVE-2022-0847 is DevOps-only: Data sees nothing but is told something is hidden.
    r = store.find_by_cve("data", "CVE-2022-0847")
    assert r["findings"] == [] and r["hidden_by_policy"] == 1


def test_unknown_caller_is_rejected(store):
    with pytest.raises(ValueError):
        store.list_findings("everyone")


def test_enums_match_the_frozen_part1_schema():
    assert set(M.SEVERITIES) == {s.value for s in SchemaSeverity}
    assert set(M.STATUSES) == {s.value for s in SchemaStatus}


# ---------------------------------------------------------------- toolbox + executor

def _toolbox(store, caller="data", hits=None):
    ctx = ToolContext(caller=caller, store=store, retriever_factory=lambda: FakeRetriever(hits))
    return build_toolbox(ctx)


def _run(toolbox, name, args):
    return execute_tool(name, json.dumps(args), toolbox, Limits(max_retries=0))


def test_tool_get_finding_denial_becomes_a_denied_record(store):
    r = _run(_toolbox(store, "data"), "get_finding", {"finding_id": DEVOPS_CVE_FINDING})
    assert r["status"] == "denied"
    assert r["result"].startswith("ACCESS DENIED")
    assert "do not try to reach it another way" in r["result"]


def test_tool_list_findings_reports_hidden_count(store):
    r = _run(_toolbox(store, "dev"), "list_findings", {"limit": 5})
    body = json.loads(r["result"])
    assert r["status"] == "ok"
    assert body["returned"] == 5 and body["matching_visible"] == 6 and body["hidden_by_policy"] == 73


@pytest.mark.parametrize("bad", ["../../etc/passwd", "a b:1", "x:y", "", "a" * 200 + ":1", "/abs/path:0"])
def test_finding_id_pattern_blocks_path_like_input(store, bad):
    r = _run(_toolbox(store), "get_finding", {"finding_id": bad})
    assert r["status"] == "invalid_args"


@pytest.mark.parametrize("bad", ["CVE-1-1", "cve", "CVE-2022-0847; DROP TABLE", "CVE-2022-0847 OR 1=1"])
def test_cve_pattern_rejects_injection_like_input(store, bad):
    assert _run(_toolbox(store), "find_by_cve", {"cve_id": bad})["status"] == "invalid_args"


def test_list_findings_rejects_unknown_enum_and_extra_args(store):
    tb = _toolbox(store)
    assert _run(tb, "list_findings", {"severity": "catastrophic"})["status"] == "invalid_args"
    assert _run(tb, "list_findings", {"caller": "security"})["status"] == "invalid_args"   # identity is never an arg


def test_search_corpus_drops_non_allow_listed_sources(store):
    hits = [
        {"chunk_id": "data/corpus/cve/CVE-1.md#0", "source": "data/corpus/cve/CVE-1.md", "doc_type": "cve",
         "section": "s", "text": "public advisory"},
        {"chunk_id": "data/raw/team/report.txt#0", "source": "data/raw/team/report.txt", "doc_type": "team_report",
         "section": "s", "text": "PRIVATE team report"},
    ]
    r = _run(_toolbox(store, hits=hits), "search_corpus", {"query": "anything", "k": 8})
    body = json.loads(r["result"])
    assert r["status"] == "ok" and body["n"] == 1
    assert "PRIVATE" not in r["result"]
    assert all(h["source"].startswith(ALLOWED_SOURCE_PREFIXES) for h in body["results"])


def test_search_corpus_caps_text_and_validates_args(store):
    hits = [{"chunk_id": "data/corpus/standard/X.md#0", "source": "data/corpus/standard/X.md",
             "doc_type": "standard", "section": "", "text": "x" * 9000}]
    tb = _toolbox(store, hits=hits)
    body = json.loads(_run(tb, "search_corpus", {"query": "x" * 2})["result"])
    assert len(body["results"][0]["text"]) == 1500
    assert _run(tb, "search_corpus", {"query": "x"})["status"] == "invalid_args"          # too short
    assert _run(tb, "search_corpus", {"query": "ok", "k": 99})["status"] == "invalid_args"
    assert _run(tb, "search_corpus", {"query": "ok", "doc_types": ["team_report"]})["status"] == "invalid_args"


# ---------------------------------------------------------------- descriptors / specs

@pytest.mark.parametrize("version,n_tools", [("v1", 4), ("v2", 5), ("v3", 5), ("v4", 6), ("v5", 6)])
def test_descriptors_pass_lint(store, version, n_tools):
    d = load_descriptors(version)
    tb = select_tools(_toolbox(store), d)
    assert len(tb) == n_tools and lint_descriptors(d, tb) == []


def test_v1_does_not_offer_the_ticket_tool_and_v2_does(store):
    assert "create_ticket_draft" not in select_tools(_toolbox(store), load_descriptors("v1"))
    assert "create_ticket_draft" in select_tools(_toolbox(store), load_descriptors("v2"))


def test_tool_specs_are_well_formed(store):
    d = load_descriptors("v1")
    tb = select_tools(_toolbox(store), d)
    specs = tool_specs(d, tb)
    assert [s["function"]["name"] for s in specs] == list(tb)
    for s in specs:
        fn, params = s["function"], s["function"]["parameters"]
        assert fn["description"] and params["type"] == "object" and params["additionalProperties"] is False
        blob = json.dumps(params)
        assert '"title"' not in blob and '"default"' not in blob and '"null"' not in blob
        for pname, prop in params["properties"].items():
            assert prop["description"], f"{fn['name']}.{pname} has no description"
    assert "required" in specs[2]["function"]["parameters"] and \
        specs[2]["function"]["parameters"]["required"] == ["finding_id"]


def test_lint_catches_descriptor_that_lies_about_the_code(store):
    d = load_descriptors("v1")
    tb = select_tools(_toolbox(store), d)
    d["get_finding"]["side_effect"] = True                 # code says read-only
    d["find_by_cve"]["description"] = "Find by CVE."       # too short to be usable
    del d["list_findings"]["params"]["limit"]              # undocumented parameter
    problems = " | ".join(lint_descriptors(d, tb))
    assert "get_finding: descriptor side_effect=True disagrees" in problems
    assert "find_by_cve: description is 3 words" in problems
    assert "list_findings: parameter 'limit' has no description" in problems


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_system_prompt_fills_placeholders(version):
    s = load_system_prompt(version, "2026-12-01", "data")
    assert "2026-12-01" in s and "access scope is: data" in s and "{today}" not in s and "{caller}" not in s


# ---------------------------------------------------------------- result size (first run: m02, fa04, x01)

def test_cve_lists_are_capped_but_the_real_total_is_reported(store):
    big = max(store._records, key=lambda i: len(store._records[i].get("cve_ids", [])))
    assert len(store._records[big]["cve_ids"]) == 980                      # the real snapshot has such a finding
    d = store.get_finding("security", big)["finding"]
    assert len(d["cve_ids"]) == M.MAX_CVES_IN_DETAIL and d["cve_count"] == 980
    row = next(f for f in store.list_findings("security", limit=20)["findings"] if f["finding_id"] == big)
    assert len(row["cve_ids"]) == M.MAX_CVES_IN_SUMMARY and row["cve_count"] == 980


def test_find_by_cve_always_lists_the_cve_it_was_asked_about_first(store):
    # the id is deep inside a 980 entry list; a plain "first 10" cut would hide it
    r = store.find_by_cve("security", "CVE-2025-15467")
    assert len(r["findings"]) == 7
    for f in r["findings"]:
        assert f["cve_ids"][0] == "CVE-2025-15467" and len(f["cve_ids"]) <= M.MAX_CVES_IN_SUMMARY


def test_no_tool_result_over_the_whole_snapshot_can_reach_the_size_limit(store):
    """Worst case over every persona and every finding/CVE: nothing may come near max_result_chars, so the
    executor cap is a safety net, not something the normal path relies on."""
    cap = Limits().max_result_chars
    worst = 0
    for caller in ("security", "data", "dev", "devops"):
        for sev in (None, "high", "medium", "low", "unknown"):
            for st in (None, "open", "resolved", "unknown", "accepted_risk"):
                worst = max(worst, len(json.dumps(store.list_findings(caller, severity=sev, status=st, limit=20))))
    for fid in store._records:
        worst = max(worst, len(json.dumps(store.get_finding("security", fid))))
    cves = {c for f in store._records.values() for c in f.get("cve_ids", [])}
    for c in cves:
        worst = max(worst, len(json.dumps(store.find_by_cve("security", c))))
    assert worst < cap / 2, f"largest result {worst} chars is too close to the {cap} cap"


def test_executor_still_shows_a_normal_result_and_the_cap_is_configurable(store):
    tb = _toolbox(store, "security")
    ok = execute_tool("list_findings", json.dumps({"limit": 20}), tb, Limits())
    assert ok["status"] == "ok" and len(ok["result"]) < 20_000
    tiny = execute_tool("list_findings", json.dumps({"limit": 20}), tb, Limits(max_result_chars=500))
    assert tiny["status"] == "result_too_large"
