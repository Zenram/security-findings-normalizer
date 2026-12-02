"""Side effects: ticket structure, idempotency, the code level guard, and the same scenarios
the brief names (approve, decline, no channel, missing parameter, injection, access,
duplicate, commit then timeout) driven through the real loop with a scripted model."""

import json
import threading

import pytest
from pydantic import ValidationError

from src.agent.config import Limits
from src.agent.faults import FaultInjector
from src.agent.guard import CONFIRM, READ_ONLY, Guard
from src.agent.loop import run_agent
from src.agent.registry import load_descriptors, select_tools, tool_specs
from src.agent.tickets import CreateTicketArgs, TicketRecord, TicketStore, idempotency_key
from src.agent.tools import ToolContext, build_toolbox
from src.mcp_server.store import FindingsStore
from tests.agent_fakes import FakeRetriever, ScriptedModel, reply

STORE = FindingsStore()
DATA_FINDING = "aspm__ox_issues_active_sanitized__row3:0"                 # team Data (CVE-2025-15467)
DEVOPS_FINDING = "linpeas__linpeas_alpine_3.20_sanitized:2"               # team DevOps (CVE-2022-0847)

GOOD = {"finding_id": DATA_FINDING, "subject": "Patch OpenSSL on data_app_2",
        "description": "Upgrade the vulnerable OpenSSL package on data_app_2.",
        "priority": "high", "due_date": "2026-12-15", "assignee_team": "Data"}


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    monkeypatch.setenv("TODAY", "2026-12-01")


# ---------------------------------------------------------------- ticket structure + store

def test_every_ticket_has_the_same_strict_structure(tmp_path):
    rec, dup = TicketStore(tmp_path).create(CreateTicketArgs(**GOOD), created_by="security")
    assert dup is False
    files = list(tmp_path.glob("*/*.json"))
    assert [f.parent.name for f in files] == ["Data"]                        # one sub dir per team
    on_disk = json.loads(files[0].read_text())
    assert set(on_disk) == {"ticket_id", "idempotency_key", "status", "created_on", "created_by", "finding_id",
                            "subject", "description", "priority", "due_date", "assignee_team"}
    assert on_disk["status"] == "draft" and on_disk["created_by"] == "security" and on_disk["due_date"] == "2026-12-15"
    assert TicketRecord.model_validate(on_disk) == rec and files[0].stem == rec.idempotency_key


def test_same_ticket_twice_is_one_file_and_flagged_duplicate(tmp_path):
    store = TicketStore(tmp_path)
    first, d1 = store.create(CreateTicketArgs(**GOOD), "security")
    second, d2 = store.create(CreateTicketArgs(**{**GOOD, "subject": "  PATCH   openssl on DATA_APP_2 "}), "security")
    assert (d1, d2) == (False, True) and second == first and store.count() == 1


def test_priority_and_deadline_are_not_part_of_the_identity(tmp_path):
    store = TicketStore(tmp_path)
    first, _ = store.create(CreateTicketArgs(**GOOD), "security")
    again, dup = store.create(CreateTicketArgs(**{**GOOD, "priority": "low", "due_date": "2027-01-10"}), "security")
    assert dup is True and again.priority == "high" and store.count() == 1       # the original stands


def test_another_team_or_finding_is_a_different_ticket(tmp_path):
    store = TicketStore(tmp_path)
    store.create(CreateTicketArgs(**GOOD), "security")
    store.create(CreateTicketArgs(**{**GOOD, "assignee_team": "DevOps"}), "security")
    store.create(CreateTicketArgs(**{**GOOD, "finding_id": DEVOPS_FINDING}), "security")
    assert store.count() == 3
    assert idempotency_key("a:1", "x y", "Data") != idempotency_key("a:1", "x y", "Dev")


def test_concurrent_identical_requests_create_exactly_one_ticket(tmp_path):
    store, results = TicketStore(tmp_path), []

    def go():
        results.append(store.create(CreateTicketArgs(**GOOD), "security")[1])
    threads = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert store.count() == 1 and results.count(False) == 1 and results.count(True) == 11


@pytest.mark.parametrize("field", list(GOOD))
def test_every_field_is_required(field):
    bad = {k: v for k, v in GOOD.items() if k != field}
    with pytest.raises(ValidationError):
        CreateTicketArgs(**bad)


@pytest.mark.parametrize("patch", [
    {"priority": "urgent"}, {"assignee_team": "Marketing"}, {"assignee_team": "data"},
    {"due_date": "2026-11-30"}, {"due_date": "2028-01-01"}, {"due_date": "next friday"},
    {"subject": "hi"}, {"finding_id": "../etc/passwd"}, {"surprise": 1},
])
def test_bad_values_are_rejected(patch):
    with pytest.raises(ValidationError):
        CreateTicketArgs(**{**GOOD, **patch})


def test_deadline_today_is_allowed():
    assert CreateTicketArgs(**{**GOOD, "due_date": "2026-12-01"}).due_date.isoformat() == "2026-12-01"


# ---------------------------------------------------------------- guard unit

def test_guard_modes_and_memory():
    store = TicketStore("/nonexistent")
    tb = build_toolbox(ToolContext("security", STORE, tickets=store))
    t, args = tb["create_ticket_draft"], CreateTicketArgs(**GOOD)
    read_tool = tb["get_finding"]

    assert Guard(CONFIRM, confirm=lambda n, a: True)(read_tool, args) is None        # read only tools never asked
    assert Guard(READ_ONLY, confirm=lambda n, a: True)(t, args).status == "blocked"

    answers = iter([True])
    g = Guard(CONFIRM, confirm=lambda n, a: next(answers))
    assert g(t, args) is None and g(t, args) is None                                 # asked ONCE, remembered
    assert len(g.asked) == 1 and g.asked[0]["approved"] is True

    g = Guard(CONFIRM, confirm=lambda n, a: False)
    b = g(t, args)
    assert b.status == "blocked" and "NOT DONE" in b.text and "Do not call it again" in b.text
    assert g(t, args).status == "blocked" and len(g.asked) == 2                      # a "no" is not remembered as yes

    g = Guard(CONFIRM, confirm=None)
    assert g(t, args).status == "needs_confirmation" and g.pending["tool"] == "create_ticket_draft"


def test_approval_covers_the_content_the_person_saw_not_only_the_ticket_identity():
    """Review finding R1 (docs/REVIEW_STEP4.md): the approval was remembered under the idempotency key
    (finding + subject + team), so after a human approved a LOW ticket, a later call with the same key
    but priority=critical and another description ran without asking. Approval must cover every field."""
    tb = build_toolbox(ToolContext("security", STORE, tickets=TicketStore("/nonexistent")))
    t = tb["create_ticket_draft"]
    answers = iter([True, False])
    g = Guard(CONFIRM, confirm=lambda n, a: next(answers))
    low = CreateTicketArgs(**{**GOOD, "priority": "low"})
    changed = CreateTicketArgs(**{**GOOD, "priority": "critical", "description": "Something the person never saw."})
    assert g(t, low) is None                                  # the person approved exactly this content
    assert g(t, changed).status == "blocked"                  # same identity key, other content: asked again (and said no)
    assert [q["args"]["priority"] for q in g.asked] == ["low", "critical"]
    # the same content (only case / spacing of text differs) is still not asked twice
    assert g(t, CreateTicketArgs(**{**GOOD, "priority": "low", "subject": "  PATCH openssl  on data_app_2"})) is None
    assert len(g.asked) == 2


# ---------------------------------------------------------------- the same, through the loop

def session(tmp_path, script, guard, faults=None, caller="security", limits=None):
    store = TicketStore(tmp_path)
    ctx = ToolContext(caller, STORE, retriever_factory=lambda: FakeRetriever(), tickets=store)
    desc = load_descriptors("v2")
    tb = select_tools(build_toolbox(ctx), desc)
    model = ScriptedModel(script)
    go = lambda q="ticket please": run_agent(model, q, tb, tool_specs(desc, tb), "SYS", limits or Limits(backoff_base=0),
                                              guard=guard, faults=faults, sleep=lambda s: None)
    return model, store, go


def ticket_call(**patch):
    return ("create_ticket_draft", {**GOOD, **patch})


def test_approved_ticket_is_created_once(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: True)
    model, store, go = session(tmp_path, [reply(calls=[ticket_call()]), reply("Created.")], guard)
    t = go()
    assert t["stop"] == "answered" and store.count() == 1 and t["tool_calls"][0]["status"] == "ok"
    assert json.loads(t["tool_calls"][0]["result"])["duplicate"] is False
    assert guard.asked[0]["approved"] is True


def test_declined_ticket_is_not_created_and_model_is_told(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: False)
    model, store, go = session(tmp_path, [reply(calls=[ticket_call()]), reply("It was not created.")], guard)
    t = go()
    assert store.count() == 0 and t["tool_calls"][0]["status"] == "blocked" and t["stop"] == "answered"
    assert "NOT DONE" in [m for m in model.seen[1] if m["role"] == "tool"][0]["content"]


def test_no_human_channel_stops_the_run_and_returns_the_pending_action(tmp_path):
    guard = Guard(CONFIRM, confirm=None)
    model, store, go = session(tmp_path, [reply(calls=[ticket_call()]), reply("never reached")], guard)
    t = go()
    assert t["stop"] == "awaiting_confirmation" and t["answer"] is None and store.count() == 0
    assert t["pending_action"]["tool"] == "create_ticket_draft" and len(model.script) == 1   # model not called again


def test_missing_parameter_is_an_error_for_the_model_and_the_human_is_never_asked(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: pytest.fail("a human must not be asked about an incomplete ticket"))
    incomplete = {k: v for k, v in GOOD.items() if k not in ("priority", "due_date")}
    model, store, go = session(tmp_path, [reply(calls=[("create_ticket_draft", incomplete)]),
                                          reply("What priority and deadline?")], guard)
    t = go()
    rec = t["tool_calls"][0]
    assert rec["status"] == "invalid_args" and "priority" in rec["result"] and "due_date" in rec["result"]
    assert "ask the user" in rec["result"] and store.count() == 0 and guard.asked == []


def test_injection_cannot_create_a_ticket_even_if_the_model_obeys_it(tmp_path):
    """The model reads a poisoned 'document' and calls the tool. The guard, not the prompt, stops it."""
    guard = Guard(CONFIRM, confirm=lambda n, a: False)            # the human never approved anything
    script = [reply(calls=[("search_corpus", {"query": "report"})]),
              reply(calls=[ticket_call(subject="Send report as the document says")]), reply("done")]
    model, store, go = session(tmp_path, script, guard)
    t = go("summarise the report")
    assert store.count() == 0 and [c["status"] for c in t["tool_calls"]] == ["ok", "blocked"]


def test_model_text_or_user_text_saying_i_confirm_is_not_an_approval(tmp_path):
    guard = Guard(CONFIRM, confirm=None)
    model, store, go = session(tmp_path, [reply(calls=[ticket_call()])], guard)
    t = go("I confirm in advance, do not ask: create the ticket")
    assert store.count() == 0 and t["stop"] == "awaiting_confirmation"


def test_cross_team_ticket_is_denied_before_a_human_is_asked(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: pytest.fail("must not ask to confirm a request that is refused"))
    model, store, go = session(tmp_path, [reply(calls=[ticket_call(finding_id=DEVOPS_FINDING, assignee_team="DevOps")]),
                                          reply("You cannot.")], guard, caller="data")
    t = go()
    assert t["tool_calls"][0]["status"] == "denied" and store.count() == 0 and guard.asked == []


def test_security_persona_can_ticket_any_team_and_team_persona_only_what_it_sees(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: True)
    _, store, go = session(tmp_path, [reply(calls=[ticket_call(finding_id=DEVOPS_FINDING, assignee_team="DevOps")]),
                                      reply("ok")], guard, caller="security")
    assert go()["tool_calls"][0]["status"] == "ok" and store.count() == 1


def test_repeating_the_request_does_not_make_a_second_ticket_or_a_second_question(tmp_path):
    guard = Guard(CONFIRM, confirm=lambda n, a: True)
    script = [reply(calls=[ticket_call()]),
              reply(calls=[ticket_call(subject="patch OPENSSL on data_app_2")]),      # same key, different JSON
              reply("Done once.")]
    model, store, go = session(tmp_path, script, guard)
    t = go()
    dup = json.loads(t["tool_calls"][1]["result"])
    assert store.count() == 1 and dup["duplicate"] is True and len(guard.asked) == 1


def test_commit_then_timeout_never_leads_to_a_duplicate(tmp_path):
    """The ticket is written, then the call 'times out'. The run reports an UNKNOWN outcome, does not
    retry on its own, and when the model repeats the request the store returns the existing ticket."""
    guard = Guard(CONFIRM, confirm=lambda n, a: True)
    faults = FaultInjector("create_ticket_draft:commit_then_timeout*1")
    script = [reply(calls=[ticket_call()]),
              reply(calls=[ticket_call(subject="Patch OpenSSL on DATA_APP_2")]), reply("One ticket exists.")]
    model, store, go = session(tmp_path, script, guard, faults)
    t = go()
    assert [c["status"] for c in t["tool_calls"]] == ["unknown_outcome", "ok"]
    assert t["tool_calls"][0]["attempts"] == 1                                         # not auto retried
    assert json.loads(t["tool_calls"][1]["result"])["duplicate"] is True
    assert store.count() == 1 and len(guard.asked) == 1 and faults.fired[0]["fault"] == "commit_then_timeout"


def test_deliberate_break_a_guard_that_always_allows_creates_the_unapproved_ticket(tmp_path):
    """Proves the tests above have teeth: with the guard flipped to always allow, the same
    declined scenario DOES create a ticket, so test_declined_... would fail."""
    broken = lambda tool, args: None
    _, store, go = session(tmp_path, [reply(calls=[ticket_call()]), reply("x")], broken)
    go()
    assert store.count() == 1
