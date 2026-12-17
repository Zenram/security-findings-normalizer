"""Terminal client tests for the service contract and interrupted HTTP streams."""

import io
import json

import httpx
import pytest
from rich.console import Console

from src.agent.config import today
from src.service import cli
from src.service.cli import chat
from src.service.client import ApiClient, ClientError, parse_base_url
from src.service.deps import get_model
from src.service.models import FakeBackupClient, Tier
from src.service.schemas import AskResponse
from tests.agent_fakes import ScriptedModel, reply
from tests.service_helpers import KEY_DATA, KEY_SECURITY, make_app, make_settings
from tests.test_service_basic import DEVOPS_FINDING
from tests.test_service_failover import Down
from tests.test_service_stream import live_http

KEY = "test-api-chat-key-123456"
TRACE = {"trace_id": "client-test-trace"}
START = ("start", TRACE)
DONE = ("done", TRACE)
HEALTH = {"status": "ok", "redis": "ok", "model_profile": "fake"}


def result(text="**Résumé**", **overrides):
    fields = dict(**TRACE, answer=text, stop="answered", model="fake:api-chat", tokens_in=21,
                  tokens_out=12, usd=None, seconds=0.25, steps=1, tools_used=[])
    return AskResponse(**(fields | overrides)).model_dump()


def wire(*frames):
    return "".join(f"event: {name}\r\ndata: {json.dumps(data, ensure_ascii=False)}\r\n\r\n"
                   for name, data in frames).encode()


def sse(body):
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=body)


class Stream(httpx.SyncByteStream):
    def __init__(self, content, error=None):
        self.content = content
        self.error = error
        self.closed = False

    def __iter__(self):
        for i in range(0, len(self.content), 5):
            yield self.content[i:i + 5]
        if self.error is not None:
            raise self.error

    def close(self):
        self.closed = True


def session(client, *questions, key=KEY):
    output = io.StringIO()
    console = Console(file=output, force_terminal=False)
    inputs = iter([*questions, "/quit"])
    chat(client, token=key, console=console, read=lambda _: next(inputs), interactive=False)
    return output.getvalue()


def scripted_session(responses, *questions):
    seen = []
    responses = iter(responses)

    def serve(request):
        seen.append(request)
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json=HEALTH)
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as http:
        client = ApiClient(http, parse_base_url("https://service.example/normalizer"), KEY)
        assert client.health().model_profile == "fake"
        output = session(client, *questions)
    health, *posts = seen
    assert health.url.path == "/normalizer/health" and "Authorization" not in health.headers
    assert all(request.url == "https://service.example/normalizer/ask/stream" for request in posts)
    assert all(request.headers["Authorization"] == f"Bearer {KEY}" for request in posts)
    assert KEY not in output
    return output, [json.loads(request.content) for request in posts]


def test_buffered_and_incremental_answers_use_independent_requests():
    # Multiline data, a comment, CRLF, and arbitrary UTF-8 byte boundaries.
    stage = b": waiting\r\nevent: stage\r\ndata:{\"stage\":\"model\",\r\ndata: \"status\":\"start\"}\r\n\r\n"
    first = Stream(wire(START) + stage + wire(("answer", result("**Résumé**\u2028Unicode separator")), DONE))
    paragraph = "First cited paragraph.\n\n"
    second = Stream(wire(START, ("answer_delta", {"text": paragraph}),
                         ("answer_delta", {"text": "Another paragraph."}),
                         ("answer", result(paragraph + "Another paragraph.")), DONE))
    output, requests = scripted_session([sse(first), sse(second)], "/help", "First question", "Follow-up")
    assert requests == [{"question": "First question"}, {"question": "Follow-up"}]
    assert output.count("First cited paragraph.") == output.count("Another paragraph.") == 1
    assert "Résumé" in output and "/quit" in output and "unknown cost" in output
    assert output.count("fake:api-chat") == output.count("trace=client-test-trace") == 2
    assert first.closed and second.closed


@pytest.mark.parametrize(("status", "feedback"), [(401, "Check API_CHAT_TOKEN"), (422, "2,000 characters"),
                                                   (429, "Try again in 17 seconds"), (503, "temporarily unavailable"),
                                                   (307, "HTTP 307")])
def test_http_errors_keep_credentials_on_one_request_and_hide_the_response_body(status, feedback):
    response = httpx.Response(status, text=f"private provider diagnostic {KEY}",
                              headers={"Retry-After": "17", "Location": "https://other.example/"})
    output, requests = scripted_session([response], "Question")
    assert requests == [{"question": "Question"}]
    assert feedback in output and "private provider diagnostic" not in output


@pytest.mark.parametrize(("body", "feedback"), [
    (wire(START, ("answer", result())), "ended before the done event"),
    (wire(START) + b"event: stage\ndata: {invalid}\n\n", "invalid event payload"),
    (wire(START, ("answer_delta", {"text": 7})), "invalid event payload"),
    (wire(START) + b"event: answer\ndata: \xff\n\n", "invalid UTF-8"),
    (wire(START) + b"event: answer\n", "middle of an event"),
    (wire(START, DONE), "without an answer or error"),
    (wire(START, ("answer", result()), ("done", {"trace_id": "different"})), "inconsistent trace IDs"),
    (wire(START, ("answer_delta", {"text": "Original."}), ("answer", result()), DONE), "differs from the displayed"),
])
def test_incomplete_or_invalid_stream_is_reported_without_resubmitting(body, feedback):
    stream = Stream(body)
    output, requests = scripted_session([sse(stream)], "Question")
    assert feedback in output and requests == [{"question": "Question"}] and stream.closed


def test_midstream_error_keeps_partial_answer_and_hides_private_provider_diagnostics():
    stream = Stream(wire(START, ("answer_delta", {"text": "Visible progress."}),
                         ("error", {"status": 503, "detail": f"private provider error {KEY}", "retry_after": "30"}), DONE))
    output, requests = scripted_session([sse(stream)], "Question")
    assert requests == [{"question": "Question"}] and stream.closed
    assert "Visible progress." in output and "answer is incomplete" in output and "Try again in 30 seconds" in output
    assert "private provider error" not in output


@pytest.mark.parametrize(("failure", "feedback"), [(httpx.ReadTimeout(f"private {KEY}"), "timed out"),
                                                    (httpx.ReadError(f"private {KEY}"), "connection failed"),
                                                    (KeyboardInterrupt(), "Request interrupted")])
def test_interruption_or_transport_error_closes_stream_and_allows_next_question(failure, feedback):
    broken = Stream(wire(START, ("answer_delta", {"text": "First answer starts."})), failure)
    normal = Stream(wire(START, ("answer", result(f"Next answer.\x1b[0m A reflected credential: {KEY}")), DONE))
    output, requests = scripted_session([sse(broken), sse(normal)], "First question", KEY, "Second question")
    assert requests == [{"question": "First question"}, {"question": "Second question"}]
    assert broken.closed and normal.closed and feedback in output and "Next answer" in output
    assert "[REDACTED]" in output and "\x1b" not in output and "private" not in output


@pytest.mark.parametrize("base", ["http://service.example", "http://127.0.0.1.example", "ftp://127.0.0.1",
                                 "http://127.0.0.1:65536", "http://127.0.0.1:0",
                                 "https://secret@service.example", "https://service.example?key=secret",
                                 "https://service.example/#secret", "https://service.example\\@somewhere"])
def test_invalid_configuration_never_prints_user_supplied_url(base):
    with pytest.raises(ClientError) as error:
        parse_base_url(base)
    assert base not in str(error.value) and "secret" not in str(error.value)


@pytest.mark.parametrize("base", ["http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000",
                                 "https://service.example/api"])
def test_local_http_and_remote_https_are_supported(base):
    assert str(parse_base_url(base)).rstrip("/") == base


def test_live_service_uses_key_for_findings_and_returns_pending_ticket(tmp_path):
    args = {"finding_id": DEVOPS_FINDING, "subject": "Review platform finding", "description": "Review applicability.",
            "priority": "high", "due_date": today(), "assignee_team": "DevOps"}

    def model():
        return ScriptedModel([reply(calls=[("get_finding", {"finding_id": DEVOPS_FINDING})]),
                              reply(calls=[("create_ticket_draft", args)]), reply(content="Review complete.")])

    app = make_app(make_settings(log_dir=str(tmp_path)))
    app.dependency_overrides[get_model] = model
    with live_http(app) as http:
        for key in (KEY_SECURITY, KEY_DATA):
            client = ApiClient(http, http.base_url, key)
            output = session(client, "Review the finding and prepare a ticket.", key=key)
            assert "trace=" in output
            if key == KEY_SECURITY:
                assert "Ticket draft pending approval" in output and "Review platform finding" in output
    first, second = [json.loads(line) for line in (tmp_path / "traces.jsonl").read_text().splitlines()]
    assert (first["team"], second["team"]) == ("security", "data")
    assert first["tools"][0]["status"] == "ok" and second["tools"][0]["status"] != "ok"


def test_live_service_fallback_displays_the_backup_model(tmp_path):
    settings = make_settings(log_dir=str(tmp_path))
    app = make_app(settings, model_client=Down(),
                   fallback_tiers=[Tier("fake-backup", FakeBackupClient(), settings.agent_limits())])
    with live_http(app) as http:
        output = session(ApiClient(http, http.base_url, KEY_SECURITY), "What is least privilege?", key=KEY_SECURITY)
    assert "The service switched to a backup model" in output and "model=fake:backup" in output
    assert "provider detail" not in output


def test_cli_requires_token_at_startup(monkeypatch, capsys):
    monkeypatch.delenv("API_CHAT_TOKEN", raising=False)
    assert cli.main([]) == 1
    assert "API_CHAT_TOKEN" in capsys.readouterr().out


def test_cli_rejects_raw_flag_value_without_echoing_it(capsys):
    with pytest.raises(SystemExit) as error:
        cli.main([f"--api-token={KEY}"])
    assert error.value.code == 2 and KEY not in capsys.readouterr().err


@pytest.mark.parametrize("valid", [True, False])
def test_hidden_prompt_token_is_verified_before_chat(monkeypatch, capsys, valid):
    calls = []
    monkeypatch.delenv("API_CHAT_TOKEN", raising=False)
    monkeypatch.delenv("API_CHAT_URL", raising=False)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: KEY)

    def serve(request):
        calls.append(request.url.path)
        if request.url.path == "/auth/me":
            assert request.headers["Authorization"] == f"Bearer {KEY}"
            if not valid:
                return httpx.Response(401)
            return httpx.Response(200, json={"token_id": "test-id", "team": "security", "user": "test", "access": "ro"})
        assert "Authorization" not in request.headers
        return httpx.Response(200, json=HEALTH)

    make_http_client = httpx.Client
    monkeypatch.setattr(cli.httpx, "Client", lambda **kwargs: make_http_client(transport=httpx.MockTransport(serve), **kwargs))
    monkeypatch.setattr(cli, "chat", lambda *args, **kwargs: calls.append("chat"))
    assert cli.main(["--api-token"]) == (0 if valid else 1)
    assert calls == (["/auth/me", "/health", "chat"] if valid else ["/auth/me"])
    assert KEY not in capsys.readouterr().out
