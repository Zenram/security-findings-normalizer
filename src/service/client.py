"""Synchronous HTTP client for the service's question stream."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from email.utils import format_datetime, parsedate_to_datetime
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from src.service.schemas import AskResponse, HealthResponse, TokenIdentity

DEFAULT_URL = "http://127.0.0.1:8000"
SSE_LINE_BREAK = re.compile(rb"\r\n|\r|\n")


class ClientError(Exception):
    """An error safe to display to the caller."""


class TraceEvent(BaseModel):
    trace_id: str = Field(min_length=1)


class StageEvent(BaseModel):
    stage: str = Field(min_length=1)
    status: str | None = None


class DeltaEvent(BaseModel):
    text: str = Field(min_length=1)


class ErrorEvent(BaseModel):
    status: int = Field(ge=400, le=599)
    retry_after: str | None = None


def parse_base_url(value: str) -> httpx.URL:
    invalid = "Set API_CHAT_URL to an HTTP(S) base URL without credentials, a query, or a fragment."
    try:
        parts = urlsplit(value)
        url = httpx.URL(value)
        if (url.scheme not in {"http", "https"} or not url.host or "@" in parts.netloc or parts.port == 0
                or any(c in value for c in "?#\\") or any(c.isspace() or ord(c) < 32 for c in value)):
            raise ClientError(invalid)
    except (ValueError, httpx.InvalidURL):
        raise ClientError(invalid) from None
    if url.scheme == "http" and url.host != "localhost":
        try:
            loopback = ip_address(url.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ClientError("API_CHAT_URL must use HTTPS for a remote service.")
    return url


def status_message(status: int, retry_after: str | None) -> str:
    if status == 401:
        return "The service denied access. Check API_CHAT_TOKEN."
    if status == 403:
        return "This token lacks permission for the request."
    if status == 422:
        return "The service rejected the question. Enter 1 to 2,000 characters."
    if status == 429:
        message = "The service rate or usage limit was reached."
    elif status == 503:
        message = "The service is temporarily unavailable."
    else:
        return f"The service returned HTTP {status}."
    if retry_after:
        if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 10:
            return f"{message} Try again in {retry_after} seconds."
        try:
            timestamp = format_datetime(parsedate_to_datetime(retry_after))
        except (ValueError, OverflowError):
            pass
        else:
            return f"{message} Try again after {timestamp}."
    return message


def event_frames(lines: Iterable[str]) -> Iterator[tuple[str, str]]:
    """Read SSE frames from complete lines, including multiline JSON payloads."""
    event = ""
    data: list[str] = []
    for index, line in enumerate(lines):
        if index == 0:
            line = line.removeprefix("\ufeff")
        if not line:
            if event or data:
                yield event, "\n".join(data)
            event = ""
            data.clear()
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if event or data:
        raise ClientError("The stream ended in the middle of an event.")


def event_lines(chunks: Iterable[bytes]) -> Iterator[str]:
    """SSE framing uses CR and LF. Other Unicode line separators can occur in JSON strings."""
    parts: list[bytes] = []
    trailing_cr = False
    try:
        for chunk in chunks:
            if trailing_cr:
                chunk = b"\r" + chunk
            trailing_cr = chunk.endswith(b"\r")
            if trailing_cr:
                chunk = chunk[:-1]
            start = 0
            for boundary in SSE_LINE_BREAK.finditer(chunk):
                parts.append(chunk[start:boundary.start()])
                yield b"".join(parts).decode("utf-8")
                parts.clear()
                start = boundary.end()
            if start < len(chunk):
                parts.append(chunk[start:])
        if parts or trailing_cr:
            yield b"".join(parts).decode("utf-8")
    except UnicodeDecodeError:
        raise ClientError("The stream sent invalid UTF-8.") from None


def read_answer(
    lines: Iterable[str], *, on_stage: Callable[[StageEvent], None], on_delta: Callable[[str], None],
) -> tuple[AskResponse, str]:
    trace_id = None
    answer = None
    failure = None
    deltas: list[str] = []
    for event, data in event_frames(lines):
        try:
            if trace_id is None:
                if event != "start":
                    raise ClientError("The answer stream did not begin with a start event.")
                trace_id = TraceEvent.model_validate_json(data, strict=True).trace_id
            elif event == "done":
                done = TraceEvent.model_validate_json(data, strict=True)
                if done.trace_id != trace_id:
                    raise ClientError("The stream returned inconsistent trace IDs.")
                if failure is not None:
                    raise ClientError(failure)
                if answer is None:
                    raise ClientError("The stream finished without an answer or error.")
                emitted = "".join(deltas)
                complete = answer.answer or ""
                if not complete.startswith(emitted):
                    raise ClientError("The final answer differs from the displayed stream.")
                return answer, complete[len(emitted):]
            elif answer is not None or failure is not None:
                raise ClientError("The stream sent another event after its final result.")
            elif event == "stage":
                on_stage(StageEvent.model_validate_json(data, strict=True))
            elif event == "answer_delta":
                text = DeltaEvent.model_validate_json(data, strict=True).text
                deltas.append(text)
                on_delta(text)
            elif event == "answer":
                answer = AskResponse.model_validate_json(data, strict=True)
                if answer.trace_id != trace_id:
                    raise ClientError("The stream returned inconsistent trace IDs.")
            elif event == "error":
                error = ErrorEvent.model_validate_json(data, strict=True)
                failure = status_message(error.status, error.retry_after)
            else:
                raise ClientError("The stream sent an unexpected event.")
        except ValidationError:
            raise ClientError("The stream sent an invalid event payload.") from None
    raise ClientError("The stream ended before the done event. Submit the question again to retry.")


@contextmanager
def handle_transport_errors() -> Iterator[None]:
    try:
        yield
    except httpx.TimeoutException:
        raise ClientError("The service timed out. Submit the question again to retry.") from None
    except httpx.RequestError:
        raise ClientError("The connection failed. Check the endpoint or submit the question again.") from None


class ApiClient:
    def __init__(self, http: httpx.Client, base_url: httpx.URL, token: str):
        self._http = http
        self._base_url = base_url
        self._auth = {"Authorization": f"Bearer {token}"}

    def _endpoint(self, path: bytes) -> httpx.URL:
        # Security: both routes stay on the configured origin and use a fixed route suffix.
        return self._base_url.copy_with(raw_path=self._base_url.raw_path.rstrip(b"/") + path)

    def health(self) -> HealthResponse:
        with handle_transport_errors():
            response = self._http.get(self._endpoint(b"/health"), follow_redirects=False, timeout=5)
        if response.status_code != 200:
            raise ClientError(status_message(response.status_code, response.headers.get("Retry-After")))
        try:
            return HealthResponse.model_validate_json(response.content, strict=True)
        except ValidationError:
            raise ClientError("The service returned an invalid health response.") from None

    def identity(self) -> TokenIdentity:
        with handle_transport_errors():
            response = self._http.get(self._endpoint(b"/auth/me"), headers=self._auth,
                                      follow_redirects=False, timeout=5)
        if response.status_code != 200:
            raise ClientError(status_message(response.status_code, response.headers.get("Retry-After")))
        try:
            return TokenIdentity.model_validate_json(response.content, strict=True)
        except ValidationError:
            raise ClientError("The service returned an invalid token identity.") from None

    def ask(
        self, question: str, *, on_stage: Callable[[StageEvent], None], on_delta: Callable[[str], None],
    ) -> tuple[AskResponse, str]:
        # Security: send credentials only to the configured service and disable redirects.
        with handle_transport_errors(), self._http.stream(
            "POST", self._endpoint(b"/ask/stream"), json={"question": question},
            headers=self._auth | {"Accept": "text/event-stream"}, follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ClientError(status_message(response.status_code, response.headers.get("Retry-After")))
            if response.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "text/event-stream":
                raise ClientError("The service returned an unexpected response type.")
            return read_answer(event_lines(response.iter_bytes()), on_stage=on_stage, on_delta=on_delta)
