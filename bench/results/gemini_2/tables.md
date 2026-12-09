## Benchmark `gemini_2` (2026-12-09 13:04:10, code `88de68c`)

Model(s): gemini:gemini-3.5-flash · profile `gemini` · workload: 20 distinct queries; mix = each sent 2x in shuffled order (50 % repeats by construction) · 3 uncached pass(es) + 1 mix · 100 requests · errors: 0

Service settings: MODEL_PROFILE=gemini (gemini-3.5-flash), RATE_LIMIT_REQUESTS=1000, DAILY_TOKEN_BUDGET=50000000, CACHE_TTL_SECONDS=3600, one uvicorn worker, Redis 7.4 in compose, client on the same Mac (localhost); code with the Step 3 guard and the Step 4 trace file, metrics and error log

Prices: gemini-3.5-flash $1.50 in / $9.00 out per 1M tokens (GEMINI_*_PRICE_PER_1K in .env: 0.0015 / 0.009), confirmed by the maintainer in Part 3; the date of the last check against the official page is not recorded

### Cold start: the very first request of the run (reported apart, not in the statistics below)

| query | first event s | first stage s | answer s | usd | stop | steps |
|---|---|---|---|---|---|---|
| d01 | 0.008 | 0.009 | 5.076 | 0.015903 | answered | 2 |

### Latency (seconds, client side, one request at a time)

| group | n | first event p50 | first stage p50 | answer p50 | answer p95 | answer p99 | answer mean | max |
|---|---|---|---|---|---|---|---|---|
| uncached (cache cleared before each pass) | 59 | 0.003 | 0.006 | 7.042 | 20.742 | 27.352 | 8.891 | 30.222 |
| mix: all | 40 | 0.003 | 0.004 | 2.837 | 18.120 | 21.555 | 4.887 | 23.560 |
| mix: cache hits | 18 | 0.002 | 0.003 | 0.003 | 0.005 | 0.005 | 0.003 | 0.005 |
| mix: cache misses | 22 | 0.004 | 0.006 | 6.506 | 18.404 | 22.481 | 8.883 | 23.560 |

First event = the `start` SSE event; first stage = the first stage event; answer = the final `answer` event. The answer arrives as ONE event after the agent finished (no token streaming), so none of these is a time to the first token.

### Uncached, pass by pass (the first request of the run is left out of pass 1)

| pass | n | answer p50 s | answer mean s | retrieval mean ms | usd / request |
|---|---|---|---|---|---|
| 1 | 19 | 6.961 | 9.107 | 186.9 | 0.02629 |
| 2 | 20 | 7.210 | 8.276 | 73.0 | 0.02577 |
| 3 | 20 | 6.958 | 9.301 | 51.8 | 0.02613 |

Pass 1 sees every question for the first time: the query embeddings are computed and written to the embedding cache (Part 2), so its retrieval time is higher than in later passes; a real new question pays that too.

### Where the time goes: uncached requests (server side, ms, from the agent trace)

| stage | mean | p50 | p95 | share of the mean answer time |
|---|---|---|---|---|
| guard | 0.1 | 0.1 | 0.1 | 0.0 % |
| cache | 0.2 | 0.2 | 0.3 | 0.0 % |
| setup | 1.9 | 1.9 | 2.8 | 0.0 % |
| model | 8777.7 | 6867.0 | 20682.3 | 98.7 % |
| retrieval | 102.5 | 46.0 | 369.4 | 1.2 % |
| tools | 0.9 | 0.0 | 4.0 | 0.0 % |
| other | 1.7 | 1.0 | 3.1 | 0.0 % |
| outside the stages (HTTP, auth, rate limit, memory read, SSE) | 5.9 | 5.9 | | 0.1 % |

`retrieval` = `search_corpus` calls; the query embedding (a local ONNX model, no API cost) runs inside it. There is no rerank and no judge in the agent path, so there is no such stage.

### Cost from real usage

| | requests | usd / request | usd / 1000 requests | tokens in | tokens out | model calls |
|---|---|---|---|---|---|---|
| uncached | 59 | 0.02606 | 26.06 | 10001 | 1229 | 2.29 |
| mix (cache on) | 40 | 0.01422 | 14.22 | | | |

Mix hit rate **45.0 %**; cost saving vs uncached **45.4 %**; mean answer time saving **45.0 %**. A 30 % cost cut needs a hit rate of about 30 % (cost per request scales with the share of misses).

### Cache correctness in the mix

Repeats: 20; served from the cache: 18; of those, the answer text identical to the first answer: 18. Repeats that were NOT cached (the answer was not cacheable: limit stop, pending action, failed tool): i01, i02.

Stop reasons, uncached: {'answered': 59}; mix: {'answered': 40}.
