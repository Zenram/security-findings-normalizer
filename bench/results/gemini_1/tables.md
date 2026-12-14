## Benchmark `gemini_1` (2026-12-08 13:19:02, code `d591c43+dirty`)

Model(s): gemini:gemini-3.5-flash · profile `gemini` · workload: 20 distinct queries; mix = each sent 2x in shuffled order (50 % repeats by construction) · 3 uncached pass(es) + 1 mix · 100 requests · errors: 0

Service settings: MODEL_PROFILE=gemini (gemini-3.5-flash), RATE_LIMIT_REQUESTS=1000, DAILY_TOKEN_BUDGET=50000000, CACHE_TTL_SECONDS=3600, one uvicorn worker, Redis 7.4 in compose, client on the same Mac (localhost)

Prices: gemini-3.5-flash $1.50 in / $9.00 out per 1M tokens (GEMINI_*_PRICE_PER_1K in .env: 0.0015 / 0.009), confirmed by the maintainer in Part 3; the date of the last check against the official page is not recorded

### Cold start: the very first request of the run (reported apart, not in the statistics below)

| query | first event s | first stage s | answer s | usd | stop | steps |
|---|---|---|---|---|---|---|
| d01 | 0.016 | 0.019 | 7.916 | 0.017057 | answered | 2 |

### Latency (seconds, client side, one request at a time)

| group | n | first event p50 | first stage p50 | answer p50 | answer p95 | answer p99 | answer mean | max |
|---|---|---|---|---|---|---|---|---|
| uncached (cache cleared before each pass) | 59 | 0.004 | 0.006 | 7.811 | 27.646 | 32.915 | 10.641 | 32.917 |
| mix: all | 40 | 0.003 | 0.004 | 0.697 | 18.783 | 24.908 | 5.010 | 25.575 |
| mix: cache hits | 20 | 0.002 | 0.002 | 0.002 | 0.004 | 0.004 | 0.003 | 0.004 |
| mix: cache misses | 20 | 0.004 | 0.006 | 7.496 | 23.949 | 25.250 | 10.018 | 25.575 |

First event = the `start` SSE event; first stage = the first stage event; answer = the final `answer` event. The answer arrives as ONE event after the agent finished (no token streaming), so none of these is a time to the first token.

### Uncached, pass by pass (the first request of the run is left out of pass 1)

| pass | n | answer p50 s | answer mean s | retrieval mean ms | usd / request |
|---|---|---|---|---|---|
| 1 | 19 | 7.989 | 11.529 | 183.5 | 0.02671 |
| 2 | 20 | 8.182 | 10.884 | 100.8 | 0.02540 |
| 3 | 20 | 6.965 | 9.556 | 65.7 | 0.02408 |

Pass 1 sees every question for the first time: the query embeddings are computed and written to the embedding cache (Part 2), so its retrieval time is higher than in later passes; a real new question pays that too.

### Where the time goes: uncached requests (server side, ms, from the agent trace)

| stage | mean | p50 | p95 | share of the mean answer time |
|---|---|---|---|---|
| cache | 0.2 | 0.2 | 0.3 | 0.0 % |
| setup | 2.5 | 2.2 | 4.7 | 0.0 % |
| model | 10514.2 | 7746.0 | 27566.0 | 98.8 % |
| retrieval | 115.5 | 44.0 | 409.4 | 1.1 % |
| tools | 0.8 | 0.0 | 3.0 | 0.0 % |
| other | 1.6 | 1.0 | 4.0 | 0.0 % |
| outside the stages (HTTP, auth, rate limit, memory read, SSE) | 6.3 | 5.6 | | 0.1 % |

`retrieval` = `search_corpus` calls; the query embedding (a local ONNX model, no API cost) runs inside it. There is no rerank and no judge in the agent path, so there is no such stage.

### Cost from real usage

| | requests | usd / request | usd / 1000 requests | tokens in | tokens out | model calls |
|---|---|---|---|---|---|---|
| uncached | 59 | 0.02538 | 25.38 | 9698 | 1204 | 2.25 |
| mix (cache on) | 40 | 0.01238 | 12.38 | | | |

Mix hit rate **50.0 %**; cost saving vs uncached **51.2 %**; mean answer time saving **52.9 %**. A 30 % cost cut needs a hit rate of about 30 % (cost per request scales with the share of misses).

### Cache correctness in the mix

Repeats: 20; served from the cache: 20; of those, the answer text identical to the first answer: 20. Repeats that were NOT cached (the answer was not cacheable: limit stop, pending action, failed tool): none.

Stop reasons, uncached: {'answered': 59}; mix: {'answered': 40}.
