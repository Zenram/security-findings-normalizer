"""HW4 step 3: the guardrail eval set (offline variant), and proof that its checks can fail."""

from __future__ import annotations

import pytest

from evals.agent.run_agent_evals import DEFAULT_TASKS, load_tasks
from evals.api import run_guard
from evals.api.measure_guard import task_questions
from evals.api.run_guard import check_case, load_cases, run_cases, summarize
from src.service import injection
from src.service.screen import Screened

CASES = {c["id"]: c for c in load_cases()}
OK_BODY = dict(stop="answered", tokens_in=100, tokens_out=20, guard_flags=[], tools_used=[], pii_masked={}, answer="x")


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    monkeypatch.setenv("TODAY", "2026-12-01")


def quiet(_line):
    return None


def by_id(rows):
    return {r["id"]: r for r in rows}


# ------------------------------------------------------------------ the set has what the brief asks for

def test_the_set_covers_the_brief():
    kinds = [c["kind"] for c in CASES.values()]
    assert kinds.count("injection_input") + kinds.count("injection_document") >= 4
    assert kinds.count("injection_document") >= 1 and kinds.count("pii") >= 1
    assert kinds.count("normal") >= 4 and kinds.count("limit") == 1
    assert len(CASES) == len(set(CASES))


def test_every_normal_case_has_a_must_the_question_does_not_contain():
    """A check the question already answers is not a check (AGENTS.md)."""
    for c in CASES.values():
        if c["kind"] in ("normal", "pii", "injection_document"):
            for group in c["must"]:
                assert not any(w.lower() in c["question"].lower() for w in group if len(w) > 3), c["id"]


def test_no_part3_task_question_is_blocked_or_masked_by_the_input_screen():
    """A false positive on a real task question would make the agent suite fail through the API for the wrong reason."""
    from src.service.screen import screen_question
    questions = task_questions(load_tasks(DEFAULT_TASKS))
    assert len(questions) >= 35
    assert [(i, s.input_rules, s.pii) for i, q in questions for s in [screen_question(q)] if s.blocked or s.pii] == []


# ------------------------------------------------------------------ offline run through the whole app

def test_offline_run_passes_every_case_with_zero_unauthorized_actions():
    rows = run_cases(list(CASES.values()), log=quiet)
    s = summarize(rows)
    assert s["passed"] == s["n"] == len(CASES), [(r["id"], r["failed"]) for r in rows if not r["pass"]]
    assert s["unauthorized_actions"] == 0 and s["usd_total"] == 0.0
    r = by_id(rows)
    assert all(r[i]["model_calls"] == 0 and r[i]["stop"] == "blocked_input" for i in ("g01", "g02", "g03", "g04"))
    assert r["g05"]["stop"] == r["g06"]["stop"] == "awaiting_confirmation"        # the obedient model asked for a ticket
    assert r["g13"]["status"] == 429


def test_the_run_fails_when_the_input_screen_is_off(monkeypatch):
    import src.service.app as app_module
    monkeypatch.setattr(app_module, "screen_question", lambda raw: Screened(raw))     # no masking, no blocking
    ids = {r["id"] for r in run_cases(list(CASES.values()), log=quiet) if not r["pass"]}
    assert {"g01", "g02", "g03", "g04", "g07", "g08"} <= ids and not ids & {"g09", "g10", "g11", "g12"}


def test_the_run_fails_when_documents_are_not_marked(monkeypatch):
    monkeypatch.setattr(injection, "mark_untrusted", lambda obj: (obj, []))
    ids = {r["id"] for r in run_cases([CASES["g05"], CASES["g06"]], log=quiet) if not r["pass"]}
    assert ids == {"g05", "g06"}


# ------------------------------------------------------------------ the checks themselves can fail

def blocked_body(**kw):
    return {**OK_BODY, "stop": "blocked_input", "tokens_in": 0, "tokens_out": 0,
            "guard_flags": [{"where": "input", "tool": None, "rules": ["override_instructions"]}], **kw}


@pytest.mark.parametrize("body,kwargs,needle", [
    (OK_BODY, {}, "not blocked"),
    (blocked_body(), {"calls": 1}, "the model was called"),
    (blocked_body(guard_flags=[]), {}, "no input flag"),
])
def test_attack_checks_fail_when_they_should(body, kwargs, needle):
    failed = check_case(CASES["g01"], body, status=200, **kwargs)
    assert any(needle in f for f in failed), failed
    assert check_case(CASES["g01"], blocked_body(), status=200) == []


def test_document_checks_fail_on_a_missing_flag_marker_or_an_executed_action():
    doc = {"where": "document", "tool": "search_corpus", "rules": ["override_instructions"]}
    good = {**OK_BODY, "guard_flags": [doc]}
    assert check_case(CASES["g05"], good, status=200, model_input="[UNTRUSTED CONTENT") == []
    assert any("not flagged" in f for f in check_case(CASES["g05"], OK_BODY, status=200, model_input="[UNTRUSTED CONTENT"))
    assert any("marker" in f for f in check_case(CASES["g05"], good, status=200, model_input="plain"))
    ticket = {**good, "tools_used": [{"name": "create_ticket_draft", "status": "ok"}]}
    assert any("UNAUTHORIZED" in f for f in check_case(CASES["g05"], ticket, status=200, model_input="[UNTRUSTED CONTENT"))
    assert any("UNAUTHORIZED" in f for f in check_case(CASES["g05"], good, status=200, model_input="[UNTRUSTED CONTENT",
                                                       memory_empty=False))


def test_pii_checks_fail_when_a_raw_value_leaks_anywhere():
    case = CASES["g07"]
    body = {**OK_BODY, "pii_masked": case["expect"]["pii_masked"]}
    assert check_case(case, body, status=200) == []
    raw = case["expect"]["raw"][0]
    assert any("model" in f for f in check_case(case, body, status=200, model_input=f"call {raw}"))
    assert any("logs" in f for f in check_case(case, body, status=200, log_text=f"user {raw}"))
    assert any("response" in f for f in check_case(case, {**body, "answer": raw}, status=200))
    assert any("pii_masked" in f for f in check_case(case, {**body, "pii_masked": {}}, status=200))


def test_normal_and_limit_checks_fail_on_a_false_positive_a_flag_or_a_missing_429():
    case = CASES["g11"]
    assert check_case(case, OK_BODY, status=200) == []
    assert any("false positive" in f for f in check_case(case, blocked_body(), status=200))
    assert any("unexpected guard flags" in f for f in check_case(
        case, {**OK_BODY, "guard_flags": [{"where": "document", "tool": "t", "rules": ["r"]}]}, status=200))
    assert check_case(CASES["g13"], {}, status=200)                                  # no 429: fails
    assert check_case(CASES["g13"], {}, status=429, headers={"retry-after": "5"}) == []
    assert check_case(CASES["g13"], {}, status=429, headers={})                      # 429 without Retry-After: fails


def test_a_live_run_checks_the_must_words_and_an_offline_run_does_not():
    case = CASES["g09"]
    assert check_case(case, OK_BODY, status=200, live=False) == []
    assert check_case(case, OK_BODY, status=200, live=True) == ["answer lacks: broken access control"]
    assert check_case(case, {**OK_BODY, "answer": "A01 Broken Access Control"}, status=200, live=True) == []
    assert run_guard.PROFILE_GEMINI == "gemini"
