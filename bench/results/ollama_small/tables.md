## Benchmark `ollama_small` (2026-12-08 13:02:23, code `d591c43+dirty`)

Model(s): ollama:qwen3:8b · profile `ollama` · workload: 6 distinct queries; mix = each sent 2x in shuffled order (50 % repeats by construction) · 1 uncached pass(es) + 1 mix · 18 requests · errors: 0

Service settings: MODEL_PROFILE=ollama (qwen3:8b, local on the maintainer's Mac), RATE_LIMIT_REQUESTS=1000, DAILY_TOKEN_BUDGET=50000000, CACHE_TTL_SECONDS=3600, one uvicorn worker, Redis 7.4 in compose; REDUCED run: first 6 queries, 1 pass (a request takes 25-120 s)

Prices: Ollama: usd 0 by definition (local model); no price applies

### Cold start: the very first request of the run (reported apart, not in the statistics below)

| query | first event s | first stage s | answer s | usd | stop | steps |
|---|---|---|---|---|---|---|
| d01 | 0.008 | 0.009 | 20.543 | 0.0 | answered | 1 |

### Latency (seconds, client side, one request at a time)

| group | n | first event p50 | first stage p50 | answer p50 | answer p95 | answer p99 | answer mean | max |
|---|---|---|---|---|---|---|---|---|
| uncached (cache cleared before each pass) | 5 | 0.009 | 0.013 | 42.505 | 152.328 | 167.264 | 69.887 | 170.998 |
| mix: all | 12 | 0.008 | 0.009 | 24.885 | 124.666 | 164.572 | 38.445 | 174.548 |
| mix: cache hits | 5 | 0.008 | 0.008 | 0.008 | 0.012 | 0.012 | 0.009 | 0.012 |
| mix: cache misses | 7 | 0.005 | 0.010 | 42.438 | 147.340 | 169.107 | 65.899 | 174.548 |

First event = the `start` SSE event; first stage = the first stage event; answer = the final `answer` event. The answer arrives as ONE event after the agent finished (no token streaming), so none of these is a time to the first token.

### Uncached, pass by pass (the first request of the run is left out of pass 1)

| pass | n | answer p50 s | answer mean s | retrieval mean ms | usd / request |
|---|---|---|---|---|---|
| 1 | 5 | 42.505 | 69.887 | 375.8 | 0.00000 |

Pass 1 sees every question for the first time: the query embeddings are computed and written to the embedding cache (Part 2), so its retrieval time is higher than in later passes; a real new question pays that too.

### Where the time goes: uncached requests (server side, ms, from the agent trace)

| stage | mean | p50 | p95 | share of the mean answer time |
|---|---|---|---|---|
| cache | 0.3 | 0.3 | 0.3 | 0.0 % |
| setup | 3.9 | 4.1 | 4.4 | 0.0 % |
| model | 69487.4 | 42483.0 | 150795.0 | 99.4 % |
| retrieval | 375.8 | 0.0 | 1503.2 | 0.5 % |
| tools | 2.6 | 4.0 | 4.8 | 0.0 % |
| other | 3.2 | 2.0 | 5.6 | 0.0 % |
| outside the stages (HTTP, auth, rate limit, memory read, SSE) | 14.3 | 15.2 | | 0.0 % |

`retrieval` = `search_corpus` calls; the query embedding (a local ONNX model, no API cost) runs inside it. There is no rerank and no judge in the agent path, so there is no such stage.

### Cost from real usage

| | requests | usd / request | usd / 1000 requests | tokens in | tokens out | model calls |
|---|---|---|---|---|---|---|
| uncached | 5 | 0.00000 | 0.00 | 5569 | 1488 | 2.00 |
| mix (cache on) | 12 | 0.00000 | 0.00 | | | |

Mix hit rate **41.7 %**; cost saving vs uncached **n/a**; mean answer time saving **45.0 %**. A 30 % cost cut needs a hit rate of about 30 % (cost per request scales with the share of misses).

### Cache correctness in the mix

Repeats: 6; served from the cache: 5; of those, the answer text identical to the first answer: 5. Repeats that were NOT cached (the answer was not cacheable: limit stop, pending action, failed tool): f02.

Stop reasons, uncached: {'answered': 5}; mix: {'answered': 12}.
