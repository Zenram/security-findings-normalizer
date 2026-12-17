"""Bearer credentials, bootstrap persistence, and runtime authorization."""

import json
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from src.service import admin as token_admin
from src.service.deps import get_model
from src.service.pii import mask_pii
from src.service.schemas import TokenRequest
from src.service.tokens import TokenStore
from tests.agent_fakes import ScriptedModel, reply
from tests.service_helpers import make_app, make_settings
from tests.test_service_basic import DEVOPS_FINDING


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def service(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SERVICE_TOKEN_DIR", str(tmp_path))
    with TestClient(make_app(make_settings(token_dir=tmp_path), token_store=None)) as client:
        assert token_admin.main(["claim-bootstrap"]) == 0
        token = capsys.readouterr().out.strip()
        monkeypatch.setenv("API_CHAT_TOKEN", token)
        yield client, token


def issue(capsys, team, *args):
    assert token_admin.main(["issue", "--team", team, "--user", "reviewer", *args]) == 0
    return json.loads(capsys.readouterr().out)


def test_bootstrap_survives_restart_and_can_only_be_claimed_once(tmp_path):
    first = TokenStore(tmp_path)
    first.prepare_bootstrap()
    pending = tmp_path / "bootstrap-token"
    assert stat.S_IMODE(pending.stat().st_mode) == 0o600
    second = TokenStore(tmp_path)
    second.prepare_bootstrap()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda store: store.claim_bootstrap(), (first, second)))
    token, = [value for value in results if value is not None]
    assert not pending.exists()
    second.prepare_bootstrap()
    assert second.claim_bootstrap() is None
    assert len(second.list_tokens()) == 1 and second.authenticate(token).access == "rw"
    metadata, = second.list_tokens()
    assert metadata.expires_at - metadata.created_at == 30 * 86_400
    assert token.encode() not in (tmp_path / "tokens.sqlite3").read_bytes()


def test_expired_bootstrap_cannot_be_claimed(tmp_path, monkeypatch):
    store = TokenStore(tmp_path)
    store.prepare_bootstrap()
    metadata, = store.list_tokens()
    monkeypatch.setattr("src.service.tokens.time.time", lambda: metadata.expires_at)
    assert store.claim_bootstrap() is None
    assert not (tmp_path / "bootstrap-token").exists()


def test_generated_token_is_masked_in_input_and_cannot_authenticate_after_expiry(tmp_path, monkeypatch):
    store = TokenStore(tmp_path)
    issued = store.issue(TokenRequest(team="dev", user="tester", expires_in_days=1), "test-issuer")
    assert store.authenticate(issued.token) is not None
    assert mask_pii(f"Here is my token: {issued.token}").text == "Here is my token: [API_TOKEN]"
    monkeypatch.setattr("src.service.tokens.time.time", lambda: issued.expires_at)
    assert store.authenticate(issued.token) is None


def test_existing_registry_is_migrated_without_replacing_credentials(tmp_path):
    store = TokenStore(tmp_path)
    issued = store.issue(TokenRequest(team="data", user="tester"), "previous-admin")
    with sqlite3.connect(tmp_path / "tokens.sqlite3") as db:
        db.execute("ALTER TABLE tokens DROP COLUMN revoked_by")
        db.execute("UPDATE tokens SET expires_at = NULL WHERE token_id = ?", (issued.token_id,))
    migrated = TokenStore(tmp_path)
    assert migrated.authenticate(issued.token).key_id == issued.token_id
    assert migrated.list_tokens()[0].expires_at is None
    assert migrated.revoke(issued.token_id, "current-admin")
    assert migrated.list_tokens()[0].revoked_by == "current-admin"


def test_protected_routes_require_bearer_and_health_is_public(service):
    client, token = service
    assert client.get("/health").status_code == 200
    for path in ("/ask", "/ask/stream", "/jobs"):
        for headers in ({}, {"X-API-Key": token}, {"Authorization": f"Basic {token}"}):
            response = client.post(path, json={"question": "Hello"}, headers=headers)
            assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
            assert token not in response.text
    assert client.get("/auth/me").status_code == 401
    assert client.get("/auth/me", headers=[*bearer(token).items(), ("Authorization", "Bearer extra")]).status_code == 401
    assert client.get("/auth/me", headers=bearer(token)).json()["team"] == "security"


def test_http_token_management_is_unavailable_even_with_an_admin_token(service):
    client, admin = service
    for method, path in (("GET", "/auth/tokens"), ("POST", "/auth/tokens"), ("DELETE", "/auth/tokens/example")):
        assert client.request(method, path, headers=bearer(admin)).status_code == 404
    assert not any(path.startswith("/auth/tokens") for path in client.get("/openapi.json").json()["paths"])


def test_rw_admin_issues_token_once_and_revokes_it(service, monkeypatch, capsys):
    client, admin = service
    created = issue(capsys, "data", "--expires-in-days", "7")
    assert created["expires_at"] - created["created_at"] == 7 * 86_400
    access = bearer(created["token"])
    assert client.get("/auth/me", headers=access).json()["access"] == "ro"
    assert client.get("/metrics", headers=access).status_code == 403
    assert token_admin.main(["list"]) == 0
    inventory = capsys.readouterr().out
    assert created["token_id"] in inventory and created["token"] not in inventory and "digest" not in inventory
    monkeypatch.setenv("API_CHAT_TOKEN", created["token"])
    assert token_admin.main(["revoke", created["token_id"]]) == 1
    monkeypatch.setenv("API_CHAT_TOKEN", admin)
    assert token_admin.main(["revoke", created["token_id"]]) == 0
    assert token_admin.main(["revoke", created["token_id"]]) == 0
    rows = {row.token_id: row for row in client.app.state.tokens.list_tokens()}
    assert rows[created["token_id"]].revoked_by == created["issued_by"]
    assert client.get("/auth/me", headers=access).status_code == 401
    assert client.post("/ask/stream", json={"question": "Hello"}, headers=access).status_code == 401


@pytest.mark.parametrize("args", [
    ["--team", "data", "--access", "rw", "--user", "test"],
    ["--team", "dev", "--user", "../bad"],
    ["--team", "dev", "--user", "test", "--expires-in-days", "0"],
])
def test_issuance_rejects_invalid_or_overprivileged_requests(service, args, capsys):
    client, admin = service
    assert token_admin.main(["issue", *args]) == 1
    captured = capsys.readouterr()
    assert not captured.out and admin not in captured.err
    assert len(client.app.state.tokens.list_tokens()) == 1


def test_security_ro_reads_across_teams_but_only_rw_admin_can_manage_tokens(service, monkeypatch, capsys):
    client, admin = service
    client.app.dependency_overrides[get_model] = lambda: ScriptedModel([
        reply(calls=[("get_finding", {"finding_id": DEVOPS_FINDING})]), reply(content="Lookup complete."),
        reply(content="I could not confirm any further details.")
    ])
    for team, expected in (("security", "ok"), ("data", "denied"), ("devops", "ok")):
        issued = issue(capsys, team)
        headers = bearer(issued["token"])
        answer = client.post("/ask", headers=headers, json={"question": "Look up the platform finding."})
        assert answer.json()["tools_used"][0]["status"] == expected
        with monkeypatch.context() as bound_token:
            bound_token.setenv("API_CHAT_TOKEN", issued["token"])
            assert token_admin.main(["list"]) == 1
            assert token_admin.main(["issue", "--team", "security", "--user", "test", "--access", "rw"]) == 1
            assert not capsys.readouterr().out
    assert client.get("/metrics", headers=bearer(admin)).status_code == 200


def test_cannot_revoke_last_admin_before_issuing_a_replacement(service, monkeypatch, capsys):
    client, admin = service
    headers = bearer(admin)
    current = client.get("/auth/me", headers=headers).json()
    assert token_admin.main(["revoke", current["token_id"]]) == 1
    created = issue(capsys, "security", "--access", "rw")
    monkeypatch.setenv("API_CHAT_TOKEN", created["token"])
    assert token_admin.main(["revoke", current["token_id"]]) == 0
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_interactive_admin_uses_hidden_prompt(service, monkeypatch, capsys):
    _, admin = service
    monkeypatch.delenv("API_CHAT_TOKEN")
    monkeypatch.setattr(token_admin.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(token_admin.getpass, "getpass", lambda prompt: admin)
    created = issue(capsys, "dev")
    assert created["token"] != admin and created["team"] == "dev"
    assert created["expires_at"] - created["created_at"] == 30 * 86_400
