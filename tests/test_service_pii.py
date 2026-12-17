"""HW4 step 3: PII masking: the rules, then end to end (model input, cache key, Redis, logs). No key, no network."""

from __future__ import annotations

import logging

import fakeredis
import pytest

from src.service.deps import get_model
from src.service.pii import install_log_masking, ipn_ok, luhn_ok, mask, mask_pii
from tests.agent_fakes import ScriptedModel, reply
from tests.service_helpers import KEY_SECURITY, make_client

H = {"Authorization": f"Bearer {KEY_SECURITY}"}


def make_ipn(first9: str) -> str:
    """A valid ІПН: the 10th digit is the checksum of the first nine."""
    s = sum(int(d) * w for d, w in zip(first9, (-1, 5, 7, 9, 4, 6, 10, 5, 7)))
    return first9 + str((s % 11) % 10)


IPN = make_ipn("284310123")
PHONE = "+380 50 123 45 67"
EMAIL = "anna.koval@corp-example.com"
CARD = "4111 1111 1111 1111"
RAW_PII = [PHONE, EMAIL, CARD, IPN]


# ------------------------------------------------------------------ the rules

@pytest.mark.parametrize("text", [
    "+380 50 123 45 67", "+380501234567", "+38 (050) 123-45-67", "380501234567", "+380 (50) 123 45 67",
    "050-123-45-67", "(044) 123 45 67", "0501234567", "+38.050.123.45.67",
])
def test_ukrainian_phone_variants_are_masked(text):
    r = mask_pii(f"call me: {text}, thanks")
    assert r.text == "call me: [PHONE], thanks" and r.counts == {"PHONE": 1}


def test_ipn_is_masked_only_with_a_valid_checksum():
    assert ipn_ok(IPN) and not ipn_ok(IPN[:-1] + str((int(IPN[-1]) + 1) % 10))
    assert mask_pii(f"ІПН {IPN}").text == "ІПН [IPN]"
    wrong = IPN[:-1] + str((int(IPN[-1]) + 1) % 10)
    assert mask_pii(f"number {wrong}").text == f"number {wrong}"            # 10 digits, bad checksum: left alone


@pytest.mark.parametrize("card", ["4111 1111 1111 1111", "4111-1111-1111-1111", "5500005555555559", "378282246310005"])
def test_cards_are_masked_only_when_luhn_is_valid(card):
    assert luhn_ok("".join(ch for ch in card if ch.isdigit()))
    assert mask_pii(f"pay with {card}.").text == "pay with [CARD]."


def test_a_long_number_that_fails_luhn_is_not_a_card():
    assert mask("order 1234567812345678") == "order 1234567812345678"


def test_email_is_masked_and_counts_are_per_kind():
    r = mask_pii(f"write to {EMAIL} or bob+tag@mail.example.org, phone {PHONE}")
    assert r.text == "write to [EMAIL] or [EMAIL], phone [PHONE]"
    assert r.counts == {"EMAIL": 2, "PHONE": 1}


@pytest.mark.parametrize("text", [
    "CVE-2021-44228 is Log4Shell", "host 192.168.100.200 port 8443", "scan of 2026-12-10 14:30:00",
    "aspm__ox_issues_active_sanitized__row3:0", "OWASP A03:2021", "version 3.0.7 and 12.34.56", "timestamp 1700000000000",
    "finding data_app_2 on ip-10-0-3-17", "SLA is 30 days (v2)",
])
def test_product_content_is_not_masked(text):
    assert mask_pii(text).counts == {} and mask(text) == text


def test_mask_leaves_text_without_pii_unchanged_and_returns_no_counts():
    assert mask_pii("What are the open critical findings?").counts == {}


# ------------------------------------------------------------------ logs

def test_every_log_record_is_masked_message_and_traceback(caplog):
    install_log_masking()
    install_log_masking()                                                    # idempotent
    logger = logging.getLogger("anything.else")                              # not the service logger: the factory covers all
    with caplog.at_level(logging.DEBUG):
        logger.info("user %s wrote %s", EMAIL, PHONE)
        try:
            raise ValueError(f"bad card {CARD} for {IPN}")
        except ValueError:
            logger.exception("failed")
    text = caplog.text
    for raw in RAW_PII:
        assert raw not in text
    assert "[EMAIL]" in text and "[PHONE]" in text and "[CARD]" in text and "[IPN]" in text


# ------------------------------------------------------------------ end to end

class Capture(ScriptedModel):
    """Scripted model that records every message list it was called with."""


def ask_with_pii(question: str, **seams):
    model = Capture([reply(content="ok")])
    with make_client(**seams) as c:
        c.app.dependency_overrides[get_model] = lambda: model
        r = c.post("/ask", json={"question": question}, headers=H)
    return r, model


def test_the_model_gets_only_masks_and_the_response_counts_them(caplog):
    question = f"My phone is {PHONE}, mail {EMAIL}, card {CARD}, ІПН {IPN}. Which findings are open?"
    with caplog.at_level(logging.DEBUG):
        r, model = ask_with_pii(question)
    assert r.status_code == 200 and r.json()["stop"] == "answered"
    assert r.json()["pii_masked"] == {"PHONE": 1, "EMAIL": 1, "CARD": 1, "IPN": 1}
    sent = "\n".join(str(m) for call in model.seen for m in call)
    for raw in RAW_PII:
        assert raw not in sent
        assert raw not in caplog.text
    assert "[PHONE]" in sent and "[EMAIL]" in sent and "Which findings are open?" in sent


def test_a_pii_question_never_reaches_redis_and_two_values_share_one_cache_entry():
    server = fakeredis.FakeServer()
    clients: list = []

    def factory(_url):
        c = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        clients.append(c)
        return c

    first = Capture([reply(content="the answer")])
    with make_client(redis_factory=factory) as c:
        c.app.dependency_overrides[get_model] = lambda: first
        a = c.post("/ask", json={"question": f"Call {PHONE} about CVE-2022-0847"}, headers=H).json()
        c.app.dependency_overrides[get_model] = lambda: Capture([])          # a second model call would fail
        b = c.post("/ask", json={"question": "Call +380 67 000 11 22 about CVE-2022-0847"}, headers=H).json()
    assert a["cache"] == "miss" and b["cache"] == "hit" and b["answer"] == "the answer"
    dump = fakeredis.FakeStrictRedis(server=server, decode_responses=True)
    blob = " ".join(f"{k} {dump.get(k)}" for k in dump.keys("*"))
    assert "380" not in blob and "123 45 67" not in blob


def test_pii_in_a_background_job_is_masked_before_the_model():
    model = Capture([reply(content="done")])
    with make_client() as c:
        c.app.dependency_overrides[get_model] = lambda: model
        job = c.post("/jobs", json={"question": f"Mail {EMAIL} the open findings"}, headers=H).json()
        status = c.get(job["status_url"], headers=H).json()
    assert status["status"] == "done" and status["result"]["pii_masked"] == {"EMAIL": 1}
    assert EMAIL not in "\n".join(str(m) for call in model.seen for m in call)


def test_a_stream_masks_too():
    model = Capture([reply(content="ok")])
    with make_client() as c:
        c.app.dependency_overrides[get_model] = lambda: model
        with c.stream("POST", "/ask/stream", json={"question": f"Phone {PHONE}?"}, headers=H) as r:
            body = "".join(r.iter_text())
    assert "event: answer" in body and PHONE not in body
    assert PHONE not in "\n".join(str(m) for call in model.seen for m in call)


def test_the_app_installs_log_masking_itself_at_startup():
    """Not only the unit test: starting the app must be enough (a mutant without the call must fail here)."""
    saved = logging.getLogRecordFactory()
    logging.setLogRecordFactory(logging.LogRecord)               # the plain factory, as in a fresh process
    try:
        with make_client():
            record = logging.getLogger("anything").makeRecord("anything", logging.INFO, __file__, 1,
                                                              "user %s", (PHONE,), None)
        assert PHONE not in record.getMessage() and "[PHONE]" in record.getMessage()
    finally:
        logging.setLogRecordFactory(saved)


def test_the_stream_cache_key_also_uses_the_masked_question():
    """/ask/stream builds its own key before the agent runs: two different phones must still share one entry."""
    model = Capture([reply(content="streamed answer")])
    with make_client() as c:
        c.app.dependency_overrides[get_model] = lambda: model
        with c.stream("POST", "/ask/stream", json={"question": f"Call {PHONE} about CVE-2022-0847"}, headers=H) as r:
            "".join(r.iter_text())
        c.app.dependency_overrides[get_model] = lambda: Capture([])
        hit = c.post("/ask", json={"question": "Call +380 67 000 11 22 about CVE-2022-0847"}, headers=H).json()
    assert hit["cache"] == "hit" and hit["answer"] == "streamed answer"
