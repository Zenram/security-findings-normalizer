"""Request and response models. A malformed request is a 422 from these, never a 500."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_QUESTION_CHARS = 2000      # the agent has a token budget; an unbounded question would spend it before the first step
DEFAULT_TOKEN_EXPIRY_DAYS = 30


class TokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    team: Literal["security", "data", "dev", "devops"]
    user: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")
    access: Literal["ro", "rw"] = "ro"
    expires_in_days: int = Field(default=DEFAULT_TOKEN_EXPIRY_DAYS, ge=1, le=365)

    @model_validator(mode="after")
    def validate_access(self):
        if self.access == "rw" and self.team != "security":
            raise ValueError("RW is available only to Security")
        return self


class TokenIdentity(BaseModel):
    token_id: str
    team: Literal["security", "data", "dev", "devops"]
    user: str
    access: Literal["ro", "rw"]


class TokenInfo(TokenIdentity):
    created_at: int
    expires_at: int | None
    revoked_at: int | None
    issued_by: str | None
    revoked_by: str | None = None


class IssuedToken(TokenInfo):
    token: str = Field(repr=False)


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")      # `team`, `user` and anything else in the body is an error

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)

    @field_validator("question")
    @classmethod
    def not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("question must not be blank")
        return v


class ToolUse(BaseModel):
    name: str
    status: str


class GuardFlag(BaseModel):
    where: str                          # input (the question was blocked) | document (a tool result was marked untrusted)
    tool: str | None = None             # the tool whose result was flagged (documents only)
    rules: list[str]                    # names of the detector rules that matched (never the matched text)


class FailedAttempt(BaseModel):
    model: str
    reason: str                         # timeout | unavailable | rate_limit: why the provider of this model counted as down


class FallbackInfo(BaseModel):
    """Present only when the primary model failed and the request was re-run on a backup tier (or every tier failed)."""
    notice: str                         # one sentence for the caller: what failed and who answered instead
    failed: list[FailedAttempt]
    answered_by: str | None             # the backup model that produced the answer; None = every tier failed (that is a 503)


class AskResponse(BaseModel):
    trace_id: str
    answer: str | None                  # None when the run stopped on a limit (see `stop`)
    stop: str                           # answered | awaiting_confirmation | blocked_input | max_steps | budget_* | model_error | ...
    stop_detail: str = ""
    pending_action: dict | None = None  # a side effect that needs a person; NOTHING was executed (D5)
    partial: dict | None = None
    model: str
    tokens_in: int
    tokens_out: int
    usd: float | None                   # None when the model price is not configured; never guessed
    seconds: float
    steps: int
    tools_used: list[ToolUse]
    cache: str = "miss"                 # hit | miss. A hit costs no tokens and no model call.
    stages_ms: dict[str, float] | None = None   # server time per stage (guard, cache, setup, model, retrieval, tools, other)
    pii_masked: dict[str, int] = Field(default_factory=dict)   # kind -> how many values of the QUESTION were masked
    guard_flags: list[GuardFlag] = Field(default_factory=list)
    fallback: FallbackInfo | None = None        # set when a backup model answered; such an answer is never cached


class JobCreated(BaseModel):
    job_id: str
    status: str
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: str                         # queued | running | done | failed
    created_at: float
    finished_at: float | None = None
    result: AskResponse | None = None
    error: str | None = None


class HealthResponse(BaseModel):
    status: str                         # ok | degraded
    redis: str                          # ok | down
    model_profile: str
