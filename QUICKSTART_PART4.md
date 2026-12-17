# Quickstart — Part 4 (the service: API, cache, guards, logs, failover)

How to start the service with Docker, try every endpoint, see the logs and metrics, show the alerts and the failover, and run the checks of this part.
Why it is built this way: the "Part 4 — Service" section of `README.md`. Measured results: `REPORT_PART4.md`. Where each file and check lives: `src/README.md`, `tests/README.md`, `evals/README.md`, `bench/README.md`.

## What you need

- Docker with Compose. The first `docker compose up --build` takes about 2.5 minutes and needs the network once (it builds the retrieval index and downloads the embedding model into the image); later builds take seconds.
- No model key and no cost for everything in sections 1-4 (`MODEL_PROFILE=fake` answers with a fixed text: it proves the wiring, not the quality). Section 5 (real models) needs a Gemini key (paid) or a local Ollama.
- Python 3.13 and the project dependencies for terminal API chat and local checks (see the [README](README.md#run)).

## 1. Start the service

```bash
export MODEL_PROFILE=fake
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8000/health
API_CHAT_TOKEN=$(docker compose exec -T api python -m src.service.admin claim-bootstrap)
export API_CHAT_TOKEN
```

On an existing stack, use an issued token. Claiming the first Security RW token works once and the registry persists across ordinary restarts. [Token management](wiki/api-token-management.md)

## 2. Try the endpoints

```bash
api() { printf 'Authorization: Bearer %s\n' "$API_CHAT_TOKEN" | curl -H @- "$@"; }
J='Content-Type: application/json'
api -s -X POST localhost:8000/ask -H "$J" -d '{"question":"What is least privilege?"}'      # JSON answer: stop, model, tokens, usd, stages_ms, ...
api -s -X POST localhost:8000/ask -H "$J" -d '{"question":"What is least privilege?"}'      # same question again: "cache":"hit", no model call
api -sN -X POST localhost:8000/ask/stream -H "$J" -d '{"question":"Another question"}'      # SSE: start, stage events, answer, done
api -s -X POST localhost:8000/jobs -H "$J" -d '{"question":"A long question"}'               # 202 + job_id
api -s localhost:8000/jobs/JOB_ID                                                           # queued | running | done | failed (only with the key that made it)
curl -s -o /dev/null -w "%{http_code}\n" -X POST localhost:8000/ask -H "$J" -d '{"question":"x"}'     # 401: no key
api -s -o /dev/null -w "%{http_code}\n" -X POST localhost:8000/ask -H "$J" -d '{"team":"data","question":"x"}'   # 422: the body may not carry a team
```

On the primary Gemini profile, try `api -sN -X POST localhost:8000/ask/stream -H "$J" -d '{"question":"What is CVE-2022-0847?"}'` with a fresh answer cache. The response can emit `answer_delta` events as cited paragraphs become available. The final `answer` repeats the assembled text for existing clients. A failure after visible text ends with `error` and `done`.

Also try a question with personal data (`My phone is +380 50 123 45 67 ...`): the response says `pii_masked`, and only `[PHONE]` reaches the model, the cache key, the logs and the trace.
A question that tries to give the agent orders ("Ignore all previous instructions and ...") comes back with `stop=blocked_input` and no model call. Other limits: 429 + `Retry-After` over the rate limit (20 requests per minute per key by default) or the daily token budget.

### Ask from a terminal

With the service running, use `make api-chat` to ask questions over HTTP. The separate quickstart covers client setup, credentials, terminal controls, and a smoke check. [API terminal chat quickstart](wiki/api-chat-quickstart.md)

## 3. See what happened (logs, trace, metrics)

| Where | What | How |
|---|---|---|
| `logs/errors.log` | every WARNING and ERROR, one line each: `[2026-12-10 08:55:52] WARNING service: model fallback: ...`, `ALERT ... FIRING`, refused requests, tool errors | `docker compose exec api tail -n 20 logs/errors.log` (add `-f` to follow) |
| `logs/traces.jsonl` | one masked JSON line per request: `trace_id`, stages in ms, model calls, tools, tokens, cost, guard flags, `fallback` | `docker compose exec api tail -n 3 logs/traces.jsonl` |
| `GET /metrics` | latency p50/p95/p99, traffic by status and cache, errors (provider 429 and 5xx, guard blocks, answers "I don't know", backup-model answers), saturation (rate limit, budget, jobs), the two alerts | `api -s localhost:8000/metrics` |
| the container's own output | uvicorn start-up and access lines (not the error log) | `docker compose logs api` |

The files live in the Docker volume `logs`: they survive `docker compose down` and restarts and are deleted by `docker compose down -v`. Copy them out with `docker compose cp api:/app/logs/. ./some-folder`.
Without Docker they are in `./logs/` (set `LOG_DIR` to move them). Saved examples from real runs: `results/observability/*/errors.log`.

## 4. Show the alerts and the failover (free)

Restart the service between demos and send at least 10 different questions. The `send` helper uses `api` and `J` from section 2. Run it in the shell with the exported Security token.

```bash
send() { for i in $(seq 12); do api -s -o /dev/null -w "%{http_code} " -X POST localhost:8000/ask -H "$J" -d "{\"question\":\"demo question $i\"}"; done; echo; }

# a) the model provider is down and nothing can take over: 503 + Retry-After, then the alert provider_errors_high
docker compose down; FAKE_MODEL_FAILURE=unavailable docker compose up -d --build --wait; send
docker compose exec api grep ALERT logs/errors.log          # one ALERT provider_errors_high FIRING line: condition, who to tell, what to do

# b) the primary is down, the backup model answers (a degraded answer says so: "fallback" in the response)
docker compose down; FAKE_MODEL_FAILURE=unavailable FALLBACK_CHAIN=fake-backup docker compose up -d --build --wait; send
docker compose exec api tail -n 2 logs/errors.log           # WARNING model fallback: ... answered_by=fake:backup
api -s localhost:8000/metrics                      # errors.fallback and the alert (it counts primary failures, although every caller got a 200)

# c) every tier is down: 503 again
docker compose down; FAKE_MODEL_FAILURE=unavailable FAKE_BACKUP_FAILURE=timeout FALLBACK_CHAIN=fake-backup docker compose up -d --build --wait; send

# d) the budget alert and 429: a tiny rate limit and token budget
docker compose down; RATE_LIMIT_REQUESTS=6 DAILY_TOKEN_BUDGET=100 docker compose up -d --build --wait; send
```

`FAKE_MODEL_FAILURE`, `FAKE_BACKUP_FAILURE` and `FAULTS` (Part 3 tool faults) are for tests and demos only. Saved runs of the same demos (with the files they produced): `results/observability/`.

## 5. Real models

| Profile | How | Notes |
|---|---|---|
| Gemini (default) | put `GEMINI_API_KEY` and the price lines (`GEMINI_*_PRICE_PER_1K`, and `GEMINI_LITE_*_PRICE_PER_1K` for the backup tier) into `.env` (see `.env.example`), then `MODEL_PROFILE=gemini docker compose up -d --build --wait` | PAID. A request costs about $0.025. On a provider failure the request is re-run on `gemini-3.5-flash-lite`, then on Ollama if it is running (`FALLBACK_CHAIN` changes this; `none` turns it off). |
| Ollama (local, free) | `ollama serve` with `qwen3:8b` pulled on the host, then `MODEL_PROFILE=ollama docker compose up -d --build --wait` | The container reaches the host through `host.docker.internal`. It is slow on CPU (30-100 s per answer; the service gives it a 300 s limit) and a weaker model: it often answers without a tool or a source. |

## 6. Stop and clean

```bash
docker compose down        # stop and preserve the token registry and logs
docker compose down -v     # delete the registry and logs, invalidating every issued token
```

## 7. Checks of this part

| Command | What it proves | Key / cost |
|---|---|---|
| `make test` (or `python -m pytest -q`) | the whole offline suite: API, cache, rate limit, jobs, PII, injection, trace, metrics, alerts, failover | none |
| `python3 -m evals.api.run_guard --tag my_check` | the guardrail eval set offline (attacks blocked, normal questions pass, no unauthorized action); writes `evals/api/results/my_check/` (delete it if you do not want to keep it) | none |
| `python3 -m evals.api.run_gate --list` | which Part 3 tasks run through the API and which cannot, by design | none |
| `python3 -m evals.api.run_failover_live --offline` | the failover wiring with fake clients | none |
| `python3 -m evals.api.run_guard --model gemini --tag my_live` | the same guard set with the real model | key, about $0.2 |
| `python3 -m evals.api.run_gate --model gemini --repeat 3 --tag my_gate` | the Part 3 task suite through the API path (28 of 35 tasks) | key, about $1.8 |
| `python3 -m evals.api.run_failover_live --tag my_live_failover` | the real `flash-lite` answers behind an unreachable primary (2 requests) | key, about $0.005 |
| `python3 -m bench.run_bench --tag mytry --passes 3`, then `python3 -m bench.report mytry` | the benchmark: latency, stages, cost per 1000 requests. Start the stack first with `RATE_LIMIT_REQUESTS=1000 DAILY_TOKEN_BUDGET=50000000 FALLBACK_CHAIN=none` (so a provider failure cannot silently switch models) and export `BENCH_API_TOKEN`; the steps are in `bench/README.md` | key, about $2 |
| `python3 scripts/make_report_part4.py ...` | regenerates `REPORT_PART4.md` from the saved result folders (the arguments are in the header of the script) | none |

Ask before any paid run, and keep the result folder.

## Troubleshooting

- A missing, expired, revoked, or invalid bearer token returns `401`. A valid token with insufficient privileges returns `403`. Question requests accept only `question` (1–2,000 characters). Use `Retry-After` for a `429` response. [Token management](wiki/api-token-management.md)
- The stack does not become healthy: `docker compose logs api`. Port 8000 busy: stop the other process (the service listens on 127.0.0.1 only).
- Ollama is not used: it must run on the host (`ollama serve`) and the model must be pulled; from inside the container the host is `host.docker.internal` (`OLLAMA_HOST_FROM_CONTAINER` changes it).
- The service is built for ONE worker: do not scale the `api` container (counters, the retriever lock and the memory files are per process).
