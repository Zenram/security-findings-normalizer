"""FastAPI dependencies. Tests replace them through `app.dependency_overrides` (no network, no key)."""

from __future__ import annotations

import asyncio
import sqlite3

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.agent.llm import ChatModel
from src.service.models import BridgeChatModel
from src.service.settings import Principal

_bearer = HTTPBearer(auto_error=False)


def get_principal(request: Request, auth: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> Principal:
    """Resolve a live token for every protected request so revocations take effect immediately."""
    unauthorized = HTTPException(status_code=401, detail="missing or invalid API token",
                                 headers={"WWW-Authenticate": "Bearer"})
    if auth is None or len(request.headers.getlist("authorization")) != 1:
        raise unauthorized
    try:
        found = request.app.state.tokens.authenticate(auth.credentials)
    except sqlite3.Error:
        raise HTTPException(503, "token verification temporarily unavailable") from None
    if found is None:
        raise unauthorized
    return found


async def get_model(request: Request) -> ChatModel:
    """The sync face of the shared async client for this request; tests override it."""
    return BridgeChatModel(request.app.state.model_client, asyncio.get_running_loop())
