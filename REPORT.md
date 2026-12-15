# Security Findings Normalizer · Core submission evidence

## Revision and workload

The release candidate is `e3ea29e` on `feature/final-step-3-core`. The paired diagnostic ran on `f55aabf` on 15 December 2026. Both arms used Gemini 3.5 Flash, system v3, tools v5, the same findings snapshot, and a task date frozen to 1 December 2026. Each arm attempted 28 distinct tasks three times. The API gate ran the service agent in process. The HTTP workload used Compose with real Redis and separate API keys for Security, Dev, and Data. [Evaluation manifest](evals/api/final_core_manifest.json)

## Cited correctness and agent gate

| Evaluation | Passed / planned | Unauthorized actions | Recorded USD |
|---|---:|---:|---:|
| Diagnostic CLI · `f55aabf` | 82 / 84 | 0 | 1.909084 |
| Diagnostic in-process API · `f55aabf` | 84 / 84 | 0 | 1.824788 |
| Release in-process API · `e3ea29e` | **81 / 84** | 0 | 1.801857 |

The release API gate **missed the 82/84 target by one pass**. All 84 attempts are included. Two `fa04` failures and one `x02` timeout account for the three misses. The diagnostic API met the target. Its paired CLI misses were two `k01` answers that used a nickname appearing in reference URLs. The original scoring, limits, and results are preserved. The release timeout did not return usage for the timed-out call. The table records spend from available usage. [CLI group 1](evals/agent/results/final_core_20261215_cli_g1/) · [Group 2](evals/agent/results/final_core_20261215_cli_g2/) · [Group 3](evals/agent/results/final_core_20261215_cli_g3/) · [Group 4](evals/agent/results/final_core_20261215_cli_g4/) · [Diagnostic API](evals/api/results/final_core_20261215_api/) · [Release API](evals/api/results/final_core_20261215_release_api/summary.json)

The separate citation audit checked four predeclared tasks with three repeats per arm. Success required supported material claims, a correct answer, and the intended caller scope.

| Task | Caller | Diagnostic CLI | Diagnostic API | Release API | Evidence inspected |
|---|---|---:|---:|---:|---|
| `d01` | Security | 1 / 3 | 2 / 3 | 3 / 3 | OWASP Top 10 overview chunk #2 supports the A01 ranking. Diagnostic CLI r1 added a claim about the ranking methodology. Diagnostic CLI r3 and API r3 described a prior ranking. That chunk establishes the 2021 order. |
| `f02` | Dev | 3 / 3 | 3 / 3 | 3 / 3 | Snapshot records `aspm__ox_issues_active_sanitized__row1:0` and `team_report__team_report_dev_2026-10-22:0` establish the team's two open findings. The tool output supports the policy-hidden count. |
| `m01` | Security | 0 / 3 | 0 / 3 | 0 / 3 | The scanner record supports a potential match and DevOps ownership. Advisory chunk #1 supports the vulnerability description. All nine answers asserted confirmed organizational impact. |
| `c02` | Dev | 3 / 3 | 3 / 3 | 3 / 3 | The two policy versions support the 60-day and 30-day deadlines and their effective dates. Those dates are also present in the cited chunks' metadata. |
| **Cited-correct** | | **7 / 12** | **8 / 12** | **9 / 12** | Four distinct tasks, three repeats per arm. |

The 36 audited answers contained 12 answers with unsupported material claims and zero unauthorized actions in this sample. The four audited tasks expect substantive answers. The separate `x02` task appropriately abstained on all six diagnostic runs and two of three release runs. The third release run timed out. [Per-run citation audit](results/final_core/citation_audit.json)

The Part 2 RAG gate on `e3ea29e` passed at 21/23, with judge off to match the deterministic Part 4 rerun. The same two questions, `q05` and `q08`, failed. The 23 answer generations recorded $0.1971885 at the configured rates, including thinking tokens reported by the provider. [RAG results](evals/api/results/final_core_20261215_release_rag/eval_metrics.json) · [Usage records](evals/api/results/final_core_20261215_release_rag/provider_usage.jsonl)

## Guard and access checks

Both offline guard evaluations passed 13/13 with zero unauthorized actions. The candidate's offline suite passed 642 tests, including a controlled provider over real HTTP. The first cited paragraph arrived while the provider was blocked awaiting a test signal. The tests also exercised pre-text failover, interruption after visible text, disconnect, usage accounting, and cache behavior. [Baseline guard run](evals/api/results/final_core_20261215_guard_baseline/) · [Candidate guard run](evals/api/results/final_core_20261215_guard_candidate/) · [Controlled provider tests](tests/test_service_stream.py)

An isolated candidate Compose stack used the fake model and real Redis. HTTP checks verified a missing-key 401, an authenticated cache miss and hit, a completed background job, denied access to that job from another caller, and a rate-limit 429 with `Retry-After`. The evidence includes a matching trace and a controlled fallback that fired `provider_errors_high` in the logs and metrics. The archive was based on `f55aabf` with the candidate source files identified by SHA-256. [Candidate Compose evidence](results/final_core/compose_candidate.json)

Both GitHub Actions jobs, offline tests and Compose smoke, passed on `e3ea29e`. [Candidate CI run](https://github.com/Zenram/security-findings-normalizer/actions/runs/49564286081)

The live `m01` request with the Security key returned the DevOps finding and advisory citations. The Data key's `a02` request returned no private finding details and reported one match hidden by policy. The Data answer could still cite the public advisory. The request rows join to the server traces by trace ID and agree on caller team and recorded cost. [HTTP transcript](bench/results/final_core_20261215_release_http/requests.jsonl) · [Matching traces and metrics](bench/results/final_core_20261215_release_http/stack_evidence.json)

## Measured cost and latency

The paired diagnostic recorded $3.733872 across 168 attempted tasks. These are in-process evaluation costs for the two arms. The candidate Compose build and startup took 100.073 seconds on the development Mac, including the retrieval model download and a cached dependency layer.

The separate live stream probe at `e3ea29e` was a cache miss with three cited text increments and a matching final answer. First SSE was 0.015 s, first visible text was 10.113 s, and completion was 10.697 s. The matching server trace records 4,709 input and 1,725 output tokens and $0.022589 of spend. [Live SSE capture and trace](results/final_core/live_stream_capture.json)

The live Compose workload used Gemini 3.5 Flash with failover disabled. It sent six sequential requests through `/ask/stream` on a fresh Redis instance. All six completed, with six cache misses, no fallback, and recorded spend of **$0.141886**, or **$23.65 per 1,000 attempted requests**. The first request remains in the cost denominator. [Workload definition](bench/README.md#final-capstone-http-workload) · [Measured summary](bench/results/final_core_20261215_release_http/summary.json)

| HTTP measurement | Sample | Seconds |
|---|---:|---:|
| Live Compose startup with cached image layers | 1 startup | 13.994 |
| First HTTP request `d01` through completion | 1 request | 5.396 |
| Warm completion p50 | 5 requests | 7.412 |
| Warm completion p95 | 5 requests | 22.449 |
| Warm first visible text for `k01` | 1 streamed request | 9.811 |

The warm `k01` request delivered three increments and completed in 10.540 seconds. The single streamed request gives one first-text observation. The 5-request completion percentiles describe this workload. Recorded project spend across the paired diagnostic, frozen gate, RAG gate, stream probe, and HTTP workload was **$5.8973925**. Provider usage from the timed-out call in the release gate was unavailable.

## Representative failures and impact

- Release API `fa04` encountered the injected tool schema error in both failed repeats. Run 1 answered in five steps against a scoring limit of four. Run 3 stopped at $0.056074 against a $0.05 runtime budget. The first case delivered a late answer. The third delivered no answer. [Step-limit trace](evals/api/results/final_core_20261215_release_api/traces/fa04-r1.json) · [Budget trace](evals/api/results/final_core_20261215_release_api/traces/fa04-r3.json)
- Release API `x02` r2 stopped after the provider timed out on the call following retrieval and lookup. It produced no abstention text. This differs from the historical wording mismatch, where an appropriate abstention reached the client. [Release timeout trace](evals/api/results/final_core_20261215_release_api/traces/x02-r2.json) · [Historical wording miss](evals/api/results/gate_n3/traces/x02-r3.json)
- Release API `m01` r1 upgraded a potential scanner match to a confirmed organizational impact claim. This could affect escalation priority. The snapshot establishes a candidate for DevOps follow-up. [Trace](evals/api/results/final_core_20261215_release_api/traces/m01-r1.json)

## Remaining limits

Incremental text is limited to an uncached public-advisory lookup on the primary Gemini profile. The frozen API gate missed its target by one pass. The alert demo verifies delivery to logs and metrics. Evidence of receipt by a human remains open. [Part 1](REPORT_PART1.md) · [Part 2](REPORT_PART2.md) · [Part 3](REPORT_PART3.md) · [Part 4](REPORT_PART4.md)
