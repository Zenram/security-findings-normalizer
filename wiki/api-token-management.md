# Service API token management

The service uses `Authorization: Bearer` for questions, jobs, and metrics. Operators issue, list, and revoke tokens through the local admin command. `/health` stays public so Docker and monitoring can check readiness. Use HTTPS for remote access.

| Token | Findings access | Manage tokens |
|---|---|---|
| Security RW | All teams | Issue, list, and revoke tokens |
| Security RO | All teams | — |
| Data, Dev, or DevOps RO | The assigned team | — |

Both Security token types can read service-wide metrics. Questions and background jobs remain available to RO tokens. Ticket actions still require human approval outside the API.

## Claim the initial admin token

On a new Docker installation, the service provisions one Security RW token valid for 30 days from creation. After the stack is healthy, claim it once before it expires. Keep the token in an approved secret store for reuse. Docker startup logs contain no token.

```bash
API_CHAT_TOKEN=$(docker compose exec -T api python -m src.service.admin claim-bootstrap)
export API_CHAT_TOKEN
```

The `auth-state` named volume persists the registry across container restarts and `docker compose down`. `docker compose down -v` deletes it and invalidates issued tokens. For a service running directly on the host, call `.venv/bin/python -m src.service.admin claim-bootstrap` with the same `SERVICE_TOKEN_DIR` as the service. The default directory is `.service-auth` in the repository.

## Issue and revoke tokens

Run the admin command inside the service container. It works directly with the local registry and prompts for your Security RW token with input hidden.

```bash
docker compose exec api python -m src.service.admin issue \
  --team data --user reviewer --access ro --expires-in-days 30
```

The command prints JSON with the full token once. Save it in your approved secret store. Newly issued tokens expire after 30 days by default. Set `--expires-in-days` to 1–365 days to override the default. Tokens that already exist keep their stored expiry. Use `--team security --access ro` for full read-only access. Only Security tokens can be issued with `--access rw`.

List token IDs and revoke a token by replacing the example ID. The inventory contains no credential values. Issue a replacement Security RW token before the last active one expires or is revoked. Issuance requires a valid Security RW token.

```bash
docker compose exec api python -m src.service.admin list
TOKEN_ID=replace-with-token-id
docker compose exec api python -m src.service.admin revoke "$TOKEN_ID"
```

For automation, inject a Security RW token into `API_CHAT_TOKEN` and use `docker compose exec -T -e API_CHAT_TOKEN api ...`. On a host-native installation, run `.venv/bin/python -m src.service.admin` with the same `SERVICE_TOKEN_DIR` as the service. Keep the admin command and its credentials outside the agent runtime.

The inventory records which administrator issued or revoked a token. Older revocations retain their timestamp and may lack an administrator ID. Future HTTP requests with a revoked or expired token receive `401`. A valid token with insufficient access receives `403`. [API terminal chat quickstart](api-chat-quickstart.md)

## Rotate before the last administrator expires

Use an active Security RW token to issue a replacement, save it in your secret store, and verify that it can run `admin list` before revoking the old token. If a team token is lost, an active Security RW operator can issue a replacement and revoke the lost token by its ID. After bootstrap has been claimed, losing every active Security RW credential causes an admin lockout even with Docker access. Keep the active administrator credentials available through your secret store. [OWASP token rotation and recovery guidance](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html#29-downtime-break-glass-backup-and-restore)

## Security references

The client guide lists the sources for bearer credentials, token generation and handling, and authorization. [Security references](api-chat-quickstart.md#security-references)

Local operator approval and server-side authorization keep credential issuance outside the model's tool permissions. [OWASP Excessive Agency](https://genai.owasp.org/llmrisk/llm062025-excessive-agency/) · [OWASP Tool Misuse and Exploitation](https://genai.owasp.org/agentic-applications-2026/asi02-tool-misuse-and-exploitation/)
