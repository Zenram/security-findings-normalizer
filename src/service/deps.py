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
    """The caller from the API key; missing or unknown is 401; constant-time compare against every stored digest."""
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
    """The sync face of the shared async client for this request; tests override it."""
    return BridgeChatModel(request.app.state.model_client, asyncio.get_running_loop())
