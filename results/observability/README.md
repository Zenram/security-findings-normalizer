# Observability and failover demo outputs (HW4 Steps 4 and 5)

Real files from the real stack (`docker compose`, real Redis). In the Step 4 table below, the first three runs use `MODEL_PROFILE=fake` and the two `ollama_*` runs use the real local model. No paid call anywhere. Made on 2026-12-09
with the Step 4 code; each folder is one run on a fresh `logs` volume (`docker compose down -v` before it).

**Step 4 runs**

| Folder | Settings | What it shows |
|---|---|---|
| `healthy/` | 5 distinct questions + 1 question with a phone number and an e-mail | `traces.jsonl` with stages, tokens, cost; the personal data is `[PHONE]` / `[EMAIL]` in the trace; `errors.log` is empty (nothing wrong) |
| `outage/` | `FAKE_MODEL_FAILURE=unavailable` (the model provider is down), 13 requests | every request is a 503; the `ERROR ... model provider failed` lines; **`ALERT provider_errors_high FIRING`** on the 10th failure (the minimum), once; `metrics_after.json` lists it as firing |
| `limits/` | `RATE_LIMIT_REQUESTS=6`, `DAILY_TOKEN_BUDGET=100`, 8 requests | **`ALERT budget_near_limit FIRING`** at 80 %, then `WARNING request refused` lines (429: budget, then rate limit) |
| `ollama_healthy/` | `MODEL_PROFILE=ollama` (`qwen3:8b`, real answers), 13 requests | real stages: one request with `search_corpus` (retrieval 862 ms, model 104 s), others without a tool; one real WARNING in `errors.log` (see below) |
| `ollama_outage/` | `MODEL_PROFILE=ollama`, the container pointed at a port where nothing listens (`OLLAMA_HOST_FROM_CONTAINER=http://host.docker.internal:11499`), 12 requests | a **real network failure**: the real client gets "Connection error", `ERROR ... model provider failed: ... unavailable: Connection error.`, 503 x 12, **`ALERT provider_errors_high FIRING`** on the 10th. The 12 requests took 16 s in total |

**Step 5 (failover) runs**, made on 2026-12-10, same method; the first two use `MODEL_PROFILE=fake`, the third the real clients. No paid call.

| Folder | Settings | What it shows |
|---|---|---|
| `failover_switch/` | `FAKE_MODEL_FAILURE=unavailable FALLBACK_CHAIN=fake-backup`, 12 questions + one with PII + one SSE request | the primary is down and every caller still gets a 200 from `fake:backup` with a `fallback` notice (`responses.json`); `WARNING ... model fallback` lines in `errors.log`; the SSE `fallback` stage event (`stream.txt`); a `failover` stage in the traces; **`ALERT provider_errors_high FIRING`** although no caller saw an error (it counts primary failures); `errors.fallback` in `metrics_after.json` |
| `failover_exhausted/` | same + `FAKE_BACKUP_FAILURE=timeout`, 12 questions + one SSE request | every tier fails: 503 + `Retry-After: 30` x12 (no 500), the SSE client gets an `error` event; `errors.fallback.exhausted` = 12 |
| `failover_ollama/` | `MODEL_PROFILE=gemini` (a dummy key; nothing is sent), `compose.override.yaml` points the Gemini host at the container, so the primary and `gemini-lite` fail with a REAL connection error and the REAL local `qwen3:8b` answers; the same question twice | answered by `ollama:qwen3:8b` after 2.5 s lost on the two Gemini tiers (`failover` stage), 41 s and 33 s in total; `fallback.notice` in `response_*.json`; the second identical question is again a cache MISS (a backup answer is never cached) |

Each folder: `traces.jsonl` (one masked JSON line per request), `errors.log` (WARNING and ERROR lines, `[date time] LEVEL logger: text`),
`metrics_before.json`, `metrics_after.json` (`GET /metrics`). The Step 5 runs add what the caller saw: `responses.json` and `stream.txt` (SSE) in `failover_switch/` and `failover_exhausted/`;
`response_1.json`, `response_2.json`, `time_1.txt`, `time_2.txt` and the `compose.override.yaml` that was used in `failover_ollama/`.

The `ollama_outage` run was made by pointing the stack at a dead port, not by stopping the Ollama app (macOS refused to quit it from a script); the failure the client sees is the same: TCP connection refused.
`ollama_healthy/errors.log` has one WARNING that is not ours: the Hugging Face cache folder inside the image (`/app/.models`) is not writable by the `app` user, so `huggingface_hub` warns when a new query is embedded. It was noise, not a failure, and is fixed in Step 5 (`/app/.models` is now owned by `app` in the Dockerfile); the saved log is from before the fix.

Make the Step 4 runs again (about 4 minutes, free; use the project venv: `.venv/bin/python`, the script needs `httpx`). Using a folder name from the table overwrites that saved run: pick a new name to keep it. The Step 5 runs are the same with the extra settings from the table
(`failover_ollama` needs `ollama serve` with `qwen3:8b` running on the host and is started with `docker compose -f compose.yaml -f results/observability/failover_ollama/compose.override.yaml up -d --wait`):

```bash
export SERVICE_API_KEYS="demo-key-0123456789abcdef:security:demo" MODEL_PROFILE=fake DEMO_API_KEY=demo-key-0123456789abcdef
RATE_LIMIT_REQUESTS=1000 FAKE_MODEL_FAILURE=unavailable docker compose up -d --build --force-recreate --wait
python3 scripts/observability_demo.py --out results/observability/outage --requests 12 --pii
docker compose cp api:/app/logs/. results/observability/outage/ && docker compose down -v
```

These files are committed for the lecturer's check only. At runtime the files are in `logs/` (gitignored); to stop tracking this folder later, see the
commented line in `.gitignore`.
