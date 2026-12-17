"""Shared helpers for the service tests: an app with fakeredis and a fake model. No network, no key."""

from __future__ import annotations

import fakeredis
from fastapi.testclient import TestClient

from src.agent.memory import MemoryStore
from src.service.app import create_app
from src.service.settings import PROFILE_FAKE, Principal, Settings

KEY_SECURITY = "test-key-security-0000000000"
KEY_DATA = "test-key-data-000000000000000"


class TestTokens:
    def authenticate(self, token: str) -> Principal | None:
        return {
            KEY_SECURITY: Principal("fixture-security", "security", "anna", "rw"),
            KEY_DATA: Principal("fixture-data", "data", "boris"),
        }.get(token)


def make_settings(**overrides) -> Settings:
    base = dict(model_profile=PROFILE_FAKE)
    base.update(overrides)
    return Settings(**base)


def fake_redis_factory(_url: str):
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def make_app(settings: Settings | None = None, redis_factory=fake_redis_factory, **seams):
    """`seams`: model_client, retriever, memory; memory defaults to an empty store so local files cannot change a test."""
    seams.setdefault("memory", MemoryStore(None))
    seams.setdefault("token_store", TestTokens())
    return create_app(settings or make_settings(), redis_factory=redis_factory, **seams)


def make_client(settings: Settings | None = None, redis_factory=fake_redis_factory, **seams) -> TestClient:
    """Use as a context manager so the lifespan runs: `with make_client() as client: ...`."""
    return TestClient(make_app(settings, redis_factory, **seams))
