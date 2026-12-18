# API terminal chat quickstart

Run these commands from the repository root. The client needs Python 3.13, Make, and a service API token. It uses the model and retrieval assets on the server.

## Start a local test service

Skip this step if you already have a running service and an issued token. For a local smoke test, use Docker with Compose. The `fake` profile returns a fixed response without a model-provider key.

```bash
MODEL_PROFILE=fake docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8000/health
API_CHAT_TOKEN=$(docker compose exec -T api python -m src.service.admin claim-bootstrap)
export API_CHAT_TOKEN
```

Check that the health response reports `status` and `redis` as `ok` and `model_profile` as `fake`. The bootstrap token can be claimed once. On an existing stack, use an issued token. [Token management](api-token-management.md)

## Run the chat

Install the client dependencies if you have yet to set up the Python environment.

```bash
test -x .venv/bin/python || python3.13 -m venv .venv
make install
```

Use the same shell where `API_CHAT_TOKEN` is exported. This is also the input for scripts.

```bash
make api-chat
```

To enter an issued token interactively, use `--api-token` with no value. The default endpoint is `http://127.0.0.1:8000`. For a remote service, set `API_CHAT_URL` to its HTTPS address in place of the example.

```bash
export API_CHAT_URL=https://findings.example.com
.venv/bin/python -m src.service.cli --api-token
```

The client validates the token before showing the question prompt. Ask `What is least privilege?` to verify the connection. With the fake profile, expect a `[fake model]` response, `stop=answered`, a trace ID, and token usage. The service uses the token to determine which findings you can see. Costs appear when the service knows the model price.

To test generated answers with Ollama, switch the service profile to `ollama` and use the same issued token for this stack. To run the host agent directly, use `make agent-chat` with your local model and team settings. The host agent session works without a service token. [Ollama data rehearsal](run-and-verify.md#3-verify-answers-and-citations-with-ollama)

## Check authentication locally

With the fake-profile service running, send a question without credentials, then use the exported token to check the authenticated caller.

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/ask \
  -H 'Content-Type: application/json' -d '{"question":"What is least privilege?"}'
printf 'Authorization: Bearer %s\n' "$API_CHAT_TOKEN" | \
  curl -fsS -H @- http://127.0.0.1:8000/auth/me
printf 'What is least privilege?\n/quit\n' | make api-chat
```

Expect `401` from the first request, `security` and `rw` in the identity response when using the bootstrap token, and `stop=answered` in the terminal output. To test issuance, team scope, and revocation, follow the [token management guide](api-token-management.md#issue-and-revoke-tokens).

If startup returns `401`, check that the token matches the service at `API_CHAT_URL` and is still active. If a request returns `429`, use the displayed retry time when the service supplies one. [Token rotation](api-token-management.md#rotate-before-the-last-administrator-expires)

## Terminal controls

| Input | Behavior |
|---|---|
| `/help` | Show available commands. |
| Arrow keys | Edit input and recall questions from this session. |
| Ctrl+C | Clear input or interrupt the current request. The server can finish in-flight provider work within its deadline. Submit the question again to retry. |
| `/quit` | Exit the chat. |

Each question runs independently. The client keeps prompt recall in memory for the current session and saves no transcript files. If the API shows a pending ticket draft, request a draft in the local agent chat to review and approve it. [Local agent chat](../README.md#terminal-chat)

On macOS, GNU Make 3.81 can retain SIGINT as its exit status after Ctrl+C even when the chat continues and `/quit` works. Run `.venv/bin/python -m src.service.cli` directly when the exit status matters.

If you started the local test service, stop it from the same shell after leaving the chat.

```bash
docker compose down
```

## Security references

- Bearer credentials in the `Authorization` header, with TLS for remote connections. [RFC 6750](https://datatracker.ietf.org/doc/html/rfc6750)
- Per-request authorization and least-privilege scopes. [OWASP Authorization Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html)
- Keep tokens out of URLs and distinguish missing authentication from insufficient authorization. [OWASP REST Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html)
- Keep secrets out of logs and support rotation and revocation. [OWASP Secrets Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)
- Generate opaque tokens from cryptographically secure randomness. [Python `secrets`](https://docs.python.org/3.13/library/secrets.html)
- Use a hidden prompt to avoid putting a token in process arguments. [MITRE CWE-214](https://cwe.mitre.org/data/definitions/214.html)
- Persist the token registry across container replacements using a named volume. [Docker Compose volumes](https://docs.docker.com/reference/compose-file/volumes/)
