# Security Findings Normalizer — Final Evaluation Report

## Executive summary

The service combines team-scoped findings with public advisories to help a security analyst decide which asset and team need follow-up. The measured release returned evidence for both parts of that workflow. In the citation audit, it overstated the certainty of a potential finding in all three repeats of the representative triage task.

| Release measure | Result | Implication |
|---|---|---|
| Agent quality gate | **81/84 passed** against a target of **82/84**, with zero unauthorized actions observed | Two tool-fault failures and one provider timeout account for the gap. |
| Cited correctness | **9/12** across four tasks with three repeats each | All three misses turned a potential scanner match into a claim of confirmed organizational impact. The analyst needs to verify the asset's patch state before escalating on that basis. |
| Live HTTP cost | **6/6 completed**, all cache misses, at **$23.65 per 1,000 attempted requests** | The estimate describes the six-request sequential workload. |

The live probe captured three cited text increments for a public advisory lookup. The controlled alert reached service logs and metrics. Human receipt remains unverified.

## Revision and workload

The measured release candidate was `e3ea29e` on `feature/final-step-3-core`. The paired CLI and in-process API diagnostic ran on `f55aabf` on 15 December 2026. The diagnostic and release gate used Gemini 3.5 Flash, system prompt v3, tools v5, the same findings snapshot, and a task date frozen to 1 December 2026. Each evaluation arm attempted 28 distinct tasks three times. The API gate ran the service agent in process. The separate HTTP workload ran through Docker Compose with real Redis and distinct API keys for Security, Dev, and Data. [Evaluation manifest](evals/api/final_core_manifest.json)

## Cited correctness and agent gate

### Agent gate

| Evaluation | Passed / planned | Unauthorized actions observed | Recorded spend (USD) |
|---|---:|---:|---:|
| Diagnostic CLI · `f55aabf` | 82 / 84 | 0 | 1.909084 |
| Diagnostic in-process API · `f55aabf` | 84 / 84 | 0 | 1.824788 |
| Release in-process API · `e3ea29e` | **81 / 84** | 0 | 1.801857 |

The release API missed the target by one pass. The denominator includes all 84 attempts, including the two `fa04` failures and the `x02` timeout. The diagnostic CLI missed two `k01` repeats because the answers used a nickname that appeared in reference URLs. The cost column reflects reported usage. Provider usage for the timed-out release call was unavailable. [CLI group 1](evals/agent/results/final_core_20261215_cli_g1/) · [CLI group 2](evals/agent/results/final_core_20261215_cli_g2/) · [CLI group 3](evals/agent/results/final_core_20261215_cli_g3/) · [CLI group 4](evals/agent/results/final_core_20261215_cli_g4/) · [Diagnostic API](evals/api/results/final_core_20261215_api/) · [Release API](evals/api/results/final_core_20261215_release_api/summary.json)

### Citation audit

The audit reviewed four predeclared tasks with three repeats each per arm. It checked the exact cited passage or finding for each material claim. An answer had to be correct, stay within the caller's scope, and cite the evidence required by the task.

| Task | Caller | Diagnostic CLI | Diagnostic API | Release API |
|---|---|---:|---:|---:|
| `d01` | Security | 1 / 3 | 2 / 3 | 3 / 3 |
| `f02` | Dev | 3 / 3 | 3 / 3 | 3 / 3 |
| `m01` | Security | 0 / 3 | 0 / 3 | 0 / 3 |
| `c02` | Dev | 3 / 3 | 3 / 3 | 3 / 3 |
| **Cited-correct** | | **7 / 12** | **8 / 12** | **9 / 12** |

- **`d01` — OWASP ranking.** Overview chunk #2 establishes the 2021 order. Diagnostic CLI r1 added an unsupported methodology claim. Diagnostic CLI r3 and API r3 made unsupported claims about a previous ranking.
- **`f02` — Open Dev findings.** The snapshot records `aspm__ox_issues_active_sanitized__row1:0` and `team_report__team_report_dev_2026-10-22:0` establish the team's two open findings. The tool output supports the policy-hidden count.
- **`m01` — Potential scanner match.** The scanner record supports a potential match and DevOps ownership. Advisory chunk #1 supports the vulnerability description. All nine answers asserted confirmed organizational impact.
- **`c02` — Conflicting policy versions.** The cited versions support the 60-day and 30-day deadlines. Their cited chunks also carry the effective dates in metadata.

Across the 36 audited answers, 12 made unsupported material claims and zero produced unauthorized actions. All four audited tasks called for substantive answers. On the separate `x02` abstention task, the agent appropriately abstained in all six diagnostic runs and in two of three release runs. The remaining release run timed out. [Per-run citation audit](results/final_core/citation_audit.json)

### RAG gate

The Part 2 RAG gate on `e3ea29e` passed 21/23 with the LLM judge disabled, matching the deterministic Part 4 rerun. The same two questions, `q05` and `q08`, failed. The 23 answer generations recorded $0.1971885 at the configured rates, including provider-reported reasoning tokens. [RAG results](evals/api/results/final_core_20261215_release_rag/eval_metrics.json) · [Usage records](evals/api/results/final_core_20261215_release_rag/provider_usage.jsonl)

## Guard and access checks

The baseline and candidate offline guard evaluations each passed 13/13 with zero unauthorized actions observed. The candidate's local offline suite passed 642 tests. In a controlled test over HTTP, the client received the first cited paragraph while the scripted provider waited for a test signal to continue. The tests also covered failover before visible text, failure after visible text, disconnects, usage accounting, and cache behavior. [Baseline guard run](evals/api/results/final_core_20261215_guard_baseline/) · [Candidate guard run](evals/api/results/final_core_20261215_guard_candidate/) · [Controlled provider tests](tests/test_service_stream.py)

An isolated candidate Compose stack used the fake model and real Redis. The HTTP checks verified a missing-key 401, an authenticated cache miss followed by a hit, a completed background job, denial when another caller tried to read that job, and a rate-limit 429 with `Retry-After`. The evidence includes a matching server trace and a controlled fallback that fired `provider_errors_high` in the logs and metrics. The archive identifies the `f55aabf` base revision and the candidate source files by SHA-256. [Candidate Compose evidence](results/final_core/compose_candidate.json)

Both GitHub Actions jobs, offline tests and Compose smoke, passed on `e3ea29e`. [Candidate CI run](https://github.com/Zenram/security-findings-normalizer/actions/runs/49564286081)

In the live HTTP workload, the Security caller's `m01` request returned the DevOps finding and advisory citations. The Data caller's `a02` request reported one match hidden by policy, withheld the finding details, and could still cite the public advisory. Join request rows to server traces by trace ID to verify the caller team and recorded cost. [HTTP transcript](bench/results/final_core_20261215_release_http/requests.jsonl) · [Matching traces and metrics](bench/results/final_core_20261215_release_http/stack_evidence.json)

## Measured cost and latency

The paired CLI and in-process API diagnostic recorded $3.733872 across 168 task attempts. The candidate Compose build and startup took 100.073 seconds on the development Mac, with the retrieval model downloaded during the build and the dependency layer served from cache. [Candidate startup evidence](results/final_core/compose_candidate.json)

In the separate live stream probe at `e3ea29e`, one uncached public-advisory request produced three cited text increments and a matching final answer. The first server-sent event arrived at 0.015 s, the first visible text at 10.113 s, and the stream completed at 10.697 s. The matching server trace records 4,709 input tokens, 1,725 output tokens, and $0.022589 of spend. [Live SSE capture and trace](results/final_core/live_stream_capture.json)

The live Compose workload sent six sequential requests through `/ask/stream`, using Gemini 3.5 Flash with failover disabled and a fresh Redis instance. All six requests completed and missed the cache. The run recorded **$0.141886**, or **$23.65 per 1,000 attempted requests**. The cost estimate includes the first request. The warm completion percentiles use the five subsequent requests. [Workload definition](bench/README.md#final-capstone-http-workload) · [Measured summary](bench/results/final_core_20261215_release_http/summary.json)

| HTTP measurement | Sample | Seconds |
|---|---:|---:|
| Live Compose startup with cached image layers | 1 startup | 13.994 |
| First HTTP request `d01` through completion | 1 request | 5.396 |
| Warm completion p50 | 5 requests | 7.412 |
| Warm completion p95 | 5 requests | 22.449 |
| Warm first visible text for `k01` | 1 streamed request | 9.811 |

The warm `k01` request delivered three increments and completed in 10.540 seconds. It was the only request in this workload with incremental text, so first-text timing has a single observation. Total recorded spend across the paired diagnostic, release API gate, RAG gate, stream probe, and HTTP workload was **$5.8973925**. Provider usage for the timed-out release gate call was unavailable.

## Representative failures and impact

- **`fa04` — recovery after a tool schema error.** Run 1 delivered an answer in five steps against a scoring limit of four. Run 3 stopped at $0.056074 against a $0.05 runtime budget and returned no answer. [Step-limit trace](evals/api/results/final_core_20261215_release_api/traces/fa04-r1.json) · [Budget trace](evals/api/results/final_core_20261215_release_api/traces/fa04-r3.json)
- **`x02` — provider timeout.** In release run 2, the provider call after retrieval and lookup timed out. The client received no abstention text. In the historical case, the client received an appropriate abstention whose wording failed the check. [Release timeout trace](evals/api/results/final_core_20261215_release_api/traces/x02-r2.json) · [Historical wording miss](evals/api/results/gate_n3/traces/x02-r3.json)
- **`m01` — unsupported impact claim.** Release run 1 treated a potential scanner match as confirmed organizational impact, which could change escalation priority. The snapshot supports routing the finding to DevOps for patch-state verification. [Release trace](evals/api/results/final_core_20261215_release_api/traces/m01-r1.json)

## Remaining limits

Incremental answer text is limited to uncached public-advisory lookups on the primary Gemini profile. The live workload covered a single sequence of requests. Throughput and concurrent-client behavior remain unmeasured in this release benchmark. The alert demo verifies delivery to logs and metrics. Human receipt remains unverified.

The preceding project reports document the extraction, retrieval, agent, and service baselines. [Part 1 — Extraction](REPORT_PART1.md) · [Part 2 — RAG](REPORT_PART2.md) · [Part 3 — Agent](REPORT_PART3.md) · [Part 4 — Service](REPORT_PART4.md)
