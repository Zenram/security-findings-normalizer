"""FastAPI dependencies. Tests replace them through `app.dependency_overrides` (no network, no key)."""

from __future__ import annotations

import asyncio
import hmac

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader

from src.agent.llm import ChatModel
from src.service.models import BridgeChatModel
from src.service.settings import Principal, key_digest

API_KEY_HEADER = "X-API-Key"
_api_key_header = APIKeyHeader(name=API_KEY_HEADER, auto_error=False)   # we answer 401 ourselves (not 403)


def get_principal(request: Request, key: str | None = Depends(_api_key_header)) -> Principal:
    """The caller, decided by the API key. A missing or unknown key is a 401, never a 500.

    The presented key is hashed and compared against EVERY stored digest in constant time, with no early exit,
    so the response time does not tell an attacker which stored key was closest."""
    unauthorized = HTTPException(status_code=401, detail="missing or invalid API key",
                                 headers={"WWW-Authenticate": "ApiKey"})
    if not key:
        raise unauthorized
    presented = key_digest(key)
    found: Principal | None = None
    for digest, principal in request.app.state.settings.api_keys.items():
        if hmac.compare_digest(presented, digest):
            found = principal
    if found is None:
        raise unauthorized
    return found


async def get_model(request: Request) -> ChatModel:
    """The chat model for this request: the sync face of the shared async client (see models.py). `async def` so it
    runs on the event loop and can capture it. Tests replace it with `app.dependency_overrides[get_model]`."""
    return BridgeChatModel(request.app.state.model_client, asyncio.get_running_loop())
