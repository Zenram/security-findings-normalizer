"""Service configuration, read once from the environment (and `.env`, via `src.config`).

Env read here: SERVICE_API_KEYS, MODEL_PROFILE, REDIS_URL, RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW_SECONDS,
DAILY_TOKEN_BUDGET, CACHE_TTL_SECONDS, RETRIEVER, AGENT_MAX_SECONDS, LOG_DIR, ALERT_ERROR_RATE, ALERT_WINDOW_SECONDS,
ALERT_MIN_REQUESTS, ALERT_BUDGET_FRACTION, FAULTS (tool faults, tests and demos only), FAKE_MODEL_FAILURE (fake profile only)
FALLBACK_CHAIN, FAKE_BACKUP_FAILURE (fake profile only) (all optional except SERVICE_API_KEYS).

Keys live in the environment only. `SERVICE_API_KEYS` is a comma separated list of `key:team:user`:

    SERVICE_API_KEYS=<long random key>:security:anna,<another key>:data:boris

The caller's team and user come from this table, NEVER from the request body (Part 3 rule: identity is
supplied by the host). The table is parsed at startup and the app refuses to start on a bad value, so a typo
cannot turn into "everybody is accepted" or "everybody is security".
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

import src.config  # noqa: F401  (side effect: loads .env)
from src.agent.config import Limits
from src.agent.faults import FaultSpecError, parse_spec
from src.config import REPO_ROOT
from src.mcp_server.models import CALLERS

DEFAULT_TOKEN_DIR = REPO_ROOT / ".service-auth"

MIN_KEY_CHARS = 16                          # a short key is guessable; refuse it at startup
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")   # the user id later names a memory file: no path characters
PROFILE_GEMINI, PROFILE_OLLAMA, PROFILE_FAKE = "gemini", "ollama", "fake"
PROFILES = (PROFILE_GEMINI, PROFILE_OLLAMA, PROFILE_FAKE)
FAKE_FAILURES = ("timeout", "rate_limit", "unavailable")      # the ModelCallError kinds the fake model can raise
# Fallback tiers, tried in this order when the primary model's PROVIDER fails (timeout, 5xx, 429); see failover.py.
TIER_GEMINI_LITE, TIER_OLLAMA, TIER_FAKE_BACKUP = "gemini-lite", "ollama", "fake-backup"
DEFAULT_CHAINS = {PROFILE_GEMINI: (TIER_GEMINI_LITE, TIER_OLLAMA), PROFILE_OLLAMA: (), PROFILE_FAKE: ()}
ALLOWED_TIERS = {PROFILE_GEMINI: (TIER_GEMINI_LITE, TIER_OLLAMA), PROFILE_OLLAMA: (), PROFILE_FAKE: (TIER_FAKE_BACKUP,)}
GEMINI_LITE_DEFAULT_MODEL = "gemini-3.5-flash-lite"


class SettingsError(ValueError):
    """The configuration is wrong. Raised at startup, never while serving a request."""


@dataclass(frozen=True)
class Principal:
    """Who is calling, as decided by the API key."""
    key_id: str       # first 8 hex chars of sha256(key): safe to log, used as the rate limit / budget key
    team: str         # access scope for the findings tools (security | data | dev | devops)
    user: str         # whose long-term memory (later steps)
    access: Literal["ro", "rw"] = "ro"


def key_digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def parse_api_keys(raw: str) -> dict[bytes, Principal]:
    """`key:team:user,...` -> {sha256(key): Principal}. The key itself is not kept in memory after this."""
    table: dict[bytes, Principal] = {}
    for item in (p.strip() for p in raw.split(",")):
        if not item:
            continue
        parts = item.split(":")
        if len(parts) != 3:
            raise SettingsError("SERVICE_API_KEYS: every entry must look like key:team:user")
        key, team, user = (p.strip() for p in parts)
        if len(key) < MIN_KEY_CHARS:
            raise SettingsError(f"SERVICE_API_KEYS: a key is shorter than {MIN_KEY_CHARS} characters")
        if team not in CALLERS:
            raise SettingsError(f"SERVICE_API_KEYS: unknown team {team!r}; expected one of {sorted(CALLERS)}")
        if not USER_RE.match(user):
            raise SettingsError("SERVICE_API_KEYS: user must be 1-40 characters of letters, digits, _ . -")
        digest = key_digest(key)
        if digest in table:
            raise SettingsError("SERVICE_API_KEYS: the same key appears twice")
        table[digest] = Principal(key_id=digest.hex()[:8], team=team, user=user)
    if not table:
        raise SettingsError("SERVICE_API_KEYS is empty: the service has no way to authenticate anybody")
    return table


OLLAMA_MAX_SECONDS = 300.0       # a local 8B model on CPU needs minutes per request (measured 2026-12-08: > 60 s)


def _chain(raw: str | None) -> tuple[str, ...] | None:
    """FALLBACK_CHAIN: unset = the profile default, `none` = no fallback, else tier names separated by commas."""
    if raw is None or not raw.strip():
        return None
    if raw.strip().lower() == "none":
        return ()
    return tuple(p.strip().lower() for p in raw.split(",") if p.strip())


def _num(name: str, default, cast):
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return cast(raw)
    except ValueError as e:
        raise SettingsError(f"{name}={raw!r} is not a valid {cast.__name__}") from e


@dataclass(frozen=True)
class Settings:
    api_keys: dict[bytes, Principal] = field(repr=False)     # repr=False: never print the table
    token_dir: Path = DEFAULT_TOKEN_DIR
    model_profile: str = PROFILE_GEMINI
    redis_url: str = "redis://localhost:6379/0"
    rate_limit_requests: int = 20           # per API key, per window
    rate_limit_window_seconds: int = 60
    daily_token_budget: int = 2_000_000     # per API key per UTC day; ~170 requests at Part 3's 11.5k tokens each
    cache_ttl_seconds: int = 3600
    retriever: bool | None = None           # None = on for real profiles, off for `fake`
    log_dir: str | None = None              # error log + trace file go here; None = no files (tests); from_env: <repo>/logs
    alert_error_rate: float = 0.2           # provider_errors_high: share of model requests that failed ...
    alert_window_seconds: int = 300         # ... in the last N seconds ...
    alert_min_requests: int = 10            # ... with at least this many model requests
    alert_budget_fraction: float = 0.8      # budget_near_limit: share of one key's daily token budget
    faults: str = ""                        # Part 3 tool faults for EVERY request (tests and demos only)
    fake_model_failure: str = ""            # fake profile only: every model call fails with this kind (timeout|rate_limit|unavailable)
    fallback_chain: tuple[str, ...] | None = None   # None = the profile's default chain; () = no fallback
    fake_backup_failure: str = ""           # fake profile only: the fake-backup tier fails too (an outage of every tier)

    @classmethod
    def from_env(cls) -> "Settings":
        flag = (os.environ.get("RETRIEVER") or "").strip().lower()
        if flag not in ("", "on", "off"):
            raise SettingsError("RETRIEVER must be on or off")
        return cls(
            api_keys=parse_api_keys(os.environ.get("SERVICE_API_KEYS", "")),
            token_dir=Path(os.environ.get("SERVICE_TOKEN_DIR") or DEFAULT_TOKEN_DIR).expanduser().resolve(),
            model_profile=(os.environ.get("MODEL_PROFILE") or PROFILE_GEMINI).strip().lower(),
            redis_url=os.environ.get("REDIS_URL") or "redis://localhost:6379/0",
            rate_limit_requests=_num("RATE_LIMIT_REQUESTS", 20, int),
            rate_limit_window_seconds=_num("RATE_LIMIT_WINDOW_SECONDS", 60, int),
            daily_token_budget=_num("DAILY_TOKEN_BUDGET", 2_000_000, int),
            cache_ttl_seconds=_num("CACHE_TTL_SECONDS", 3600, int),
            retriever=None if flag == "" else flag == "on",
            log_dir=os.environ.get("LOG_DIR") or str(REPO_ROOT / "logs"),
            alert_error_rate=_num("ALERT_ERROR_RATE", 0.2, float),
            alert_window_seconds=_num("ALERT_WINDOW_SECONDS", 300, int),
            alert_min_requests=_num("ALERT_MIN_REQUESTS", 10, int),
            alert_budget_fraction=_num("ALERT_BUDGET_FRACTION", 0.8, float),
            faults=(os.environ.get("FAULTS") or "").strip(),
            fake_model_failure=(os.environ.get("FAKE_MODEL_FAILURE") or "").strip().lower(),
            fallback_chain=_chain(os.environ.get("FALLBACK_CHAIN")),
            fake_backup_failure=(os.environ.get("FAKE_BACKUP_FAILURE") or "").strip().lower(),
        )

    def __post_init__(self) -> None:
        if self.model_profile not in PROFILES:
            raise SettingsError(f"MODEL_PROFILE={self.model_profile!r}; expected one of {PROFILES}")
        for name in ("rate_limit_requests", "rate_limit_window_seconds", "daily_token_budget", "cache_ttl_seconds"):
            if getattr(self, name) < 1:
                raise SettingsError(f"{name} must be >= 1")
        if not 0 < self.alert_error_rate <= 1 or not 0 < self.alert_budget_fraction <= 1:
            raise SettingsError("ALERT_ERROR_RATE and ALERT_BUDGET_FRACTION must be in (0, 1]")
        if self.alert_window_seconds < 1 or self.alert_min_requests < 1:
            raise SettingsError("ALERT_WINDOW_SECONDS and ALERT_MIN_REQUESTS must be >= 1")
        try:
            parse_spec(self.faults)
        except FaultSpecError as e:
            raise SettingsError(f"FAULTS: {e}") from e
        if self.fake_model_failure and self.fake_model_failure not in FAKE_FAILURES:
            raise SettingsError(f"FAKE_MODEL_FAILURE={self.fake_model_failure!r}; expected one of {FAKE_FAILURES}")
        if self.fake_model_failure and self.model_profile != PROFILE_FAKE:
            raise SettingsError("FAKE_MODEL_FAILURE only works with MODEL_PROFILE=fake")
        if self.fake_backup_failure and self.fake_backup_failure not in FAKE_FAILURES:
            raise SettingsError(f"FAKE_BACKUP_FAILURE={self.fake_backup_failure!r}; expected one of {FAKE_FAILURES}")
        if self.fake_backup_failure and self.model_profile != PROFILE_FAKE:
            raise SettingsError("FAKE_BACKUP_FAILURE only works with MODEL_PROFILE=fake")
        allowed = ALLOWED_TIERS[self.model_profile]
        for tier in self.fallback_chain or ():
            if tier not in allowed:
                raise SettingsError(f"FALLBACK_CHAIN: {tier!r} is not allowed with MODEL_PROFILE={self.model_profile} "
                                    f"(allowed: {', '.join(allowed) or 'none'})")
        if len(set(self.fallback_chain or ())) != len(self.fallback_chain or ()):
            raise SettingsError("FALLBACK_CHAIN: a tier appears twice")

    @property
    def use_retriever(self) -> bool:
        return self.retriever if self.retriever is not None else self.model_profile != PROFILE_FAKE

    def agent_limits(self) -> Limits:
        """The Part 3 execution limits. Ollama gets a longer wall clock (unless AGENT_MAX_SECONDS is set)."""
        return self.limits_for(TIER_OLLAMA if self.model_profile == PROFILE_OLLAMA else "primary")

    def limits_for(self, tier: str) -> Limits:
        """The limits of ONE attempt: every tier has its own clock, so time lost on a failed tier is not taken from the next."""
        limits = Limits.from_env()
        if tier == TIER_OLLAMA and not os.environ.get("AGENT_MAX_SECONDS"):
            limits = replace(limits, max_seconds=OLLAMA_MAX_SECONDS)
        return limits

    @property
    def chain(self) -> tuple[str, ...]:
        """The fallback tiers in use (after the primary)."""
        return DEFAULT_CHAINS[self.model_profile] if self.fallback_chain is None else self.fallback_chain
