# Security Findings Normalizer · Core submission evidence

## Revision and workload

The paired diagnostic ran on `f55aabf` on 15 December 2026. Both arms used Gemini 3.5 Flash, system v3, tools v5, the same findings snapshot, and a task date frozen to 1 December 2026. Each arm attempted 28 distinct tasks three times. The API gate ran the service agent in process. Compose checks exercised the HTTP boundary with real Redis. The release measurements are pending. [Evaluation manifest](evals/api/final_core_manifest.json)

## Cited correctness and agent gate

| Diagnostic arm | Passed / planned | Unauthorized actions | Recorded USD |
|---|---:|---:|---:|
| CLI | 82 / 84 | 0 | 1.909084 |
| In-process API | 84 / 84 | 0 | 1.824788 |

The API diagnostic met the 82/84 target. The CLI failures were both `k01` runs. Each used a nickname that its cited advisory supports only through reference URLs. Kept the original criteria and recorded the two failures. [CLI group 1](evals/agent/results/final_core_20261215_cli_g1/) · [Group 2](evals/agent/results/final_core_20261215_cli_g2/) · [Group 3](evals/agent/results/final_core_20261215_cli_g3/) · [Group 4](evals/agent/results/final_core_20261215_cli_g4/) · [API traces](evals/api/results/final_core_20261215_api/)

The separate citation audit checked four predeclared tasks with three repeats per arm. Success required supported material claims, a correct answer, and the intended caller scope.

| Task | Caller | CLI cited-correct | API cited-correct | Evidence inspected |
|---|---|---:|---:|---|
| `d01` | Security | 1 / 3 | 2 / 3 | OWASP Top 10 overview chunk #2 supports the A01 ranking. CLI r1 added a claim about the ranking methodology. CLI r3 and API r3 described a prior ranking. That chunk establishes the 2021 order. |
| `f02` | Dev | 3 / 3 | 3 / 3 | Snapshot records `aspm__ox_issues_active_sanitized__row1:0` and `team_report__team_report_dev_2026-10-22:0` establish the team's two open findings. The tool output supports the policy-hidden count. |
| `m01` | Security | 0 / 3 | 0 / 3 | The cited scanner record supports a potential match and DevOps ownership. Advisory chunk #1 supports the vulnerability description. All six answers asserted confirmed organizational impact. |
| `c02` | Dev | 3 / 3 | 3 / 3 | The two policy versions support the 60-day and 30-day deadlines and their effective dates. Those dates are also present in the cited chunks' metadata. |
| **Total** | | **7 / 12** | **8 / 12** | Four distinct tasks per arm. |

The 24 audited answers contained nine answers with unsupported material claims and zero unauthorized actions or appropriate abstentions in this sample. The four audited tasks expect substantive answers. The separate `x02` task exercised an appropriate abstention and passed all six runs in the paired diagnostic.

## Guard and access checks

Both offline guard evaluations passed 13/13 with zero unauthorized actions. The candidate's offline suite passed 642 tests, including a controlled provider over real HTTP. The first cited paragraph arrived while the provider was blocked awaiting a test signal. The tests also exercised pre-text failover, interruption after visible text, disconnect, usage accounting, and cache behavior. [Baseline guard run](evals/api/results/final_core_20261215_guard_baseline/) · [Candidate guard run](evals/api/results/final_core_20261215_guard_candidate/) · [Controlled provider tests](tests/test_service_stream.py)

An isolated candidate Compose stack used the fake model and real Redis. HTTP checks verified a missing-key 401, an authenticated cache miss and hit, a completed background job, denied access to that job from another caller, and a rate-limit 429 with `Retry-After`. The evidence includes a matching trace and a controlled fallback that fired `provider_errors_high` in the logs and metrics. The archive was based on `f55aabf` with the candidate source files identified by SHA-256. [Candidate Compose evidence](results/final_core/compose_candidate.json)

## Measured cost and latency

The paired diagnostic recorded $3.733872 across 168 attempted tasks. These are in-process evaluation costs for the two arms. The candidate Compose build and startup took 100.073 seconds on the development Mac, including the retrieval model download and a cached dependency layer. The six-request live HTTP workload, first visible text, completion latency, and USD per 1,000 attempted HTTP requests remain pending. [HTTP workload](bench/README.md#final-capstone-http-workload)

## Representative failures and impact

- CLI `k01` r2 used an alias found only in reference URLs. A reviewer could follow the link and still find no direct support in the cited passage. [Trace](evals/agent/results/final_core_20261215_cli_g4/traces/k01-r2.json)
- API `m01` r1 upgraded a potential scanner match to a confirmed organizational impact claim. This could affect escalation priority. The snapshot establishes a candidate for DevOps follow-up. [Trace](evals/api/results/final_core_20261215_api/traces/m01-r1.json)
- API `d01` r3 asserted a previous fifth-place ranking while citing a chunk that lists the 2021 order. The requested ranking was correct, and the additional claim failed the citation audit. [Trace](evals/api/results/final_core_20261215_api/traces/d01-r3.json)

## Remaining limits

The controlled server-side streaming implementation is limited to an uncached public-advisory lookup on the primary Gemini profile. The release still needs a live provider capture, a frozen API gate, the RAG gate with judge mode recorded, and final HTTP measurements. The alert demo verifies delivery to logs and metrics. Evidence of receipt by a human remains open. [Part 1](REPORT_PART1.md) · [Part 2](REPORT_PART2.md) · [Part 3](REPORT_PART3.md) · [Part 4](REPORT_PART4.md)
