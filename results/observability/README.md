# Observability demo outputs (HW4 Step 4)

Real files from the real stack (`docker compose`, real Redis). The first three runs use `MODEL_PROFILE=fake`; the two `ollama_*` runs use the real local model. No paid call anywhere. Made on 2026-12-09
with the code of this branch; each folder is one run on a fresh `logs` volume (`docker compose down -v` before it).

| Folder | Settings | What it shows |
|---|---|---|
| `healthy/` | 5 distinct questions + 1 question with a phone number and an e-mail | `traces.jsonl` with stages, tokens, cost; the personal data is `[PHONE]` / `[EMAIL]` in the trace; `errors.log` is empty (nothing wrong) |
| `outage/` | `FAKE_MODEL_FAILURE=unavailable` (the model provider is down), 13 requests | every request is a 503; the `ERROR ... model provider failed` lines; **`ALERT provider_errors_high FIRING`** on the 10th failure (the minimum), once; `metrics_after.json` lists it as firing |
| `limits/` | `RATE_LIMIT_REQUESTS=6`, `DAILY_TOKEN_BUDGET=100`, 8 requests | **`ALERT budget_near_limit FIRING`** at 80 %, then `WARNING request refused` lines (429: budget, then rate limit) |
| `ollama_healthy/` | `MODEL_PROFILE=ollama` (`qwen3:8b`, real answers), 13 requests | real stages: one request with `search_corpus` (retrieval 862 ms, model 104 s), others without a tool; one real WARNING in `errors.log` (see below) |
| `ollama_outage/` | `MODEL_PROFILE=ollama`, the container pointed at a port where nothing listens (`OLLAMA_HOST_FROM_CONTAINER=http://host.docker.internal:11499`), 12 requests | a **real network failure**: the real client gets "Connection error", `ERROR ... model provider failed: ... unavailable: Connection error.`, 503 x 12, **`ALERT provider_errors_high FIRING`** on the 10th. The 12 requests took 16 s in total |

Each folder: `traces.jsonl` (one masked JSON line per request), `errors.log` (WARNING and ERROR lines, `[date time] LEVEL logger: text`),
`metrics_before.json`, `metrics_after.json` (`GET /metrics`).

The `ollama_outage` run was made by pointing the stack at a dead port, not by stopping the Ollama app (macOS refused to quit it from a script); the failure the client sees is the same: TCP connection refused.
`ollama_healthy/errors.log` has one WARNING that is not ours: the Hugging Face cache folder inside the image (`/app/.models`) is not writable by the `app` user, so `huggingface_hub` warns when a new query is embedded. It is noise, not a failure (see the handoff).

Make them again (about 4 minutes, free):

```bash
export SERVICE_API_KEYS="demo-key-0123456789abcdef:security:demo" MODEL_PROFILE=fake DEMO_API_KEY=demo-key-0123456789abcdef
RATE_LIMIT_REQUESTS=1000 FAKE_MODEL_FAILURE=unavailable docker compose up -d --build --force-recreate --wait
python3 scripts/observability_demo.py --out results/observability/outage --requests 12 --pii
docker compose cp api:/app/logs/. results/observability/outage/ && docker compose down -v
```

These files are committed for the lecturer's check only. At runtime the files are in `logs/` (gitignored); to stop tracking this folder later, see the
commented line in `.gitignore`.
