# `bench/` — latency and cost benchmark of the running service (Part 4, Step 2)

Measures how fast and how expensive the service is: latency per request, where the time goes (stage by stage), cost per 1,000 requests and
how much the answer cache saves. It sends real HTTP requests to a **running** service, so the numbers include the whole path (auth, rate limit,
screens, cache, agent, model). The tables in `REPORT_PART4.md` are generated from the files saved here.

| File | What it is |
|---|---|
| `queries.json` | The workload: the ids of 20 distinct, read-only questions taken from `evals/agent/tasks.json` (docs, findings, CVE, abstain, a bad id, an injection summary). No ticket, memory or budget-limit tasks: the API cannot execute them. |
| `run_bench.py` | The runner: sends the questions one at a time through `POST /ask/stream` and saves one row per request. |
| `report.py` | Turns the saved rows into the tables (`tables.md`, `tables.json`). Every number comes from `requests.jsonl`. |
| `results/<tag>/` | One folder per run (see "Saved runs"). |

## What a run does

1. **Uncached passes** (`--passes`, default 3): before each pass the answer cache is cleared (the `ans:*` keys only, once per pass, never inside a pass),
   then the 20 distinct questions run once each. The first request of the first pass is reported separately as the cold start.
2. **Mix**: the cache is cleared once, then every question is sent twice (`--copies 2`) in a shuffled, seeded order: 40 requests, 50 % repeats by construction.
   Hits and misses happen naturally; nothing is cleared inside the mix.

The requests are sequential, so the latencies are single-user latencies. Times: *first event* = the `start` event (the server accepted the request),
*first stage* = the first stage event, *answer* = the `answer` event (the agent finished). There is **no token streaming**, so none of these is a token latency.

## How to run

```bash
# 1. Start the stack with the SAME settings as the run you want to measure, with the limits raised and the model failover off
#    (a provider failure must not silently switch the model during a measured run). GEMINI_API_KEY comes from .env.
KEY=$(openssl rand -hex 24)                          # any string of 16+ characters
export SERVICE_API_KEYS="${KEY}:security:bench"      # in zsh write ${KEY}:..., not $KEY:...
MODEL_PROFILE=gemini RATE_LIMIT_REQUESTS=1000 DAILY_TOKEN_BUDGET=50000000 FALLBACK_CHAIN=none docker compose up -d --build --wait

# 2. Run the benchmark (PAID with Gemini, about $2). The tag is the result folder name and must be new.
export BENCH_API_KEY="${KEY}"
python3 -m bench.run_bench --tag mytry --passes 3 \
    --price-note 'gemini-3.5-flash $1.50 in / $9.00 out per 1M tokens, checked <date>' \
    --service-note 'MODEL_PROFILE=gemini, RATE_LIMIT_REQUESTS=1000, DAILY_TOKEN_BUDGET=50000000, FALLBACK_CHAIN=none'

# 3. Make the tables
python3 -m bench.report mytry                        # writes bench/results/mytry/tables.md and tables.json
```

`MODEL_PROFILE=ollama` is free but slow (a request takes 25-120 s): use `--limit-queries 6 --passes 1` and a larger `--timeout`.
Every `docker compose` command needs `SERVICE_API_KEYS` in the environment.

Options of `run_bench.py`:

| Option | Default | Meaning |
|---|---|---|
| `--tag` (required) | | Result folder name under `bench/results/`. An existing folder is never overwritten: pick a new tag. |
| `--key` | `$BENCH_API_KEY` | The API key to send. |
| `--url` | `http://127.0.0.1:8000` | The service address. |
| `--passes` | 3 | Uncached passes over the 20 questions. |
| `--copies` | 2 | Mix: how many times each question is sent (2 = 50 % repeats). |
| `--limit-queries` | all | Use only the first N questions (smoke runs). |
| `--seed` | 7 | Seed of the mix order. |
| `--flush-cmd` | `docker compose exec -T redis redis-cli EVAL ... 0` | The shell command that clears the `ans:*` keys and prints how many it deleted. Rate and budget keys stay. |
| `--max-usd` | 3.0 | Stops the run when the summed cost passes this value; the partial results are saved. |
| `--price-note`, `--service-note` | empty | Prices (with date and source) and service settings, copied into the report. |
| `--timeout` | 400 | Seconds per request. |

A `429` aborts the run: raise `RATE_LIMIT_REQUESTS` and `DAILY_TOKEN_BUDGET` on the service.

## Reading the result

`bench/results/<tag>/tables.md`, in this order:
- **`n` first.** With a few dozen requests p99 is close to the maximum, so `n` is always shown.
- **Cold start**, reported apart from the statistics.
- **Latency** (p50, p95, p99; seconds, client side), also pass by pass.
- **Where the time goes** (server side, ms, from the agent trace): guard, cache, setup, model, retrieval, tools, other. A result made before Step 3 has no `guard` stage (shown as n/a).
- **Cost from real usage**: cost per request and per 1,000 requests for the uncached passes and for the mix, and the cache hit rate (a repeat that is not a hit is an answer that was not cacheable).
- **Cache correctness in the mix**: whether the answer served from the cache is identical to the first one.

Compare only like with like: the same model, the same workload, the same code. `meta.json` records the code (`git_head`; `+dirty` means uncommitted changes),
the prices and the service settings of the run.

## Saved runs (`bench/results/`)

| Tag | What it is |
|---|---|
| `gemini_1` | The main run: Gemini, 3 passes + mix. |
| `gemini_2` | The re-run for Step 4 (`REPORT_PART4.md`, re-run table); it also has `logs_summary.json`. |
| `ollama_small` | Local `qwen3:8b`, a REDUCED run: the first 6 questions, 1 pass. |

Each folder: `meta.json` (settings of the run), `requests.jsonl` (one row per request), `tables.json`, `tables.md`. Never edit these files by hand: if a number is wrong, fix the cause and run again with a new tag.
Tests (offline, against the real app with fakeredis): `tests/test_bench.py`.
