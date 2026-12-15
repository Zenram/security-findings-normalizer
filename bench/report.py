"""Tables for REPORT_PART4 from the saved benchmark rows (HW4 step 2). Every number comes from `requests.jsonl`.

    python3 -m bench.report <tag>        ->  bench/results/<tag>/tables.md and tables.json

Percentiles use linear interpolation (the numpy default); with n samples p99 is close to the maximum, so n is always shown.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

from bench.run_bench import RESULTS_DIR

STAGES = ("guard", "cache", "setup", "model", "retrieval", "tools", "other")   # `guard` is absent in results made before Step 3: shown as n/a
NEEDED_HIT_RATE_FOR_MINUS_30 = 0.30       # cost per request scales with the miss share, so -30 % needs a 30 % hit rate


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    pos = (len(v) - 1) * q / 100
    lo, hi = int(pos), min(int(pos) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def lat(values: list[float]) -> dict:
    vals = [x for x in values if x is not None]
    return {"n": len(vals), "p50": pct(vals, 50), "p95": pct(vals, 95), "p99": pct(vals, 99),
            "mean": statistics.fmean(vals) if vals else None, "max": max(vals) if vals else None}


def load(tag_dir: Path) -> tuple[dict, list[dict]]:
    meta = json.loads((tag_dir / "meta.json").read_text(encoding="utf-8"))
    rows = [json.loads(x) for x in (tag_dir / "requests.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    return meta, rows


def ok(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["status"] == 200 and r["answer_s"] is not None]


def analyse(meta: dict, rows: list[dict]) -> dict:
    first = next((r for r in rows if r["first_request"]), None)
    steady = [r for r in rows if not r["first_request"]]
    unc = ok([r for r in steady if r["phase"] == "uncached"])
    mix = ok([r for r in steady if r["phase"] == "mix"]) + ([first] if first and first["phase"] == "mix" else [])
    mix_hit = [r for r in mix if r["cache"] == "hit"]
    mix_miss = [r for r in mix if r["cache"] != "hit"]
    errors = [r for r in rows if r["status"] != 200 or r["answer_s"] is None]

    def block(rs: list[dict]) -> dict:
        return {"answer_s": lat([r["answer_s"] for r in rs]), "first_event_s": lat([r["first_event_s"] for r in rs]),
                "first_stage_s": lat([r["first_stage_s"] for r in rs])}

    stages = {}
    for s in STAGES:
        vals = [r["stages_ms"][s] for r in unc if r.get("stages_ms") and s in r["stages_ms"]]
        stages[s] = {"mean": statistics.fmean(vals) if vals else None, "p50": pct(vals, 50), "p95": pct(vals, 95)}
    outside = [r["answer_s"] * 1000 - sum(r["stages_ms"].values()) for r in unc if r.get("stages_ms")]

    def usd(rs: list[dict]) -> float | None:
        vals = [r["usd"] for r in rs]
        return None if not vals or any(v is None for v in vals) else statistics.fmean(vals)

    by_pass = {}
    for n_pass in sorted({r["pass"] for r in unc}):
        rs = [r for r in unc if r["pass"] == n_pass]
        by_pass[n_pass] = {"n": len(rs), "answer_p50": pct([r["answer_s"] for r in rs], 50),
                           "answer_mean": statistics.fmean(r["answer_s"] for r in rs),
                           "retrieval_ms_mean": _mean([r["stages_ms"]["retrieval"] for r in rs if r.get("stages_ms")]),
                           "usd_mean": usd(rs)}
    unc_usd, mix_usd = usd(unc), usd(mix)
    hit_rate = len(mix_hit) / len(mix) if mix else None
    # a repeat that was NOT a hit: the answer was not cacheable (a limit stop, a pending action, a failed tool)
    seen: dict[str, dict] = {}
    repeats = []
    for r in sorted(mix, key=lambda r: r["idx"]) if mix else []:
        if r["query_id"] in seen:
            repeats.append((seen[r["query_id"]], r))
        else:
            seen[r["query_id"]] = r
    same = [b["answer_sha"] == a["answer_sha"] for a, b in repeats if b["cache"] == "hit"]
    not_cached = sorted({b["query_id"] for a, b in repeats if b["cache"] != "hit"})
    streamed = [r for r in steady if r.get("text_deltas", 0)]
    attempted_usd = usd(rows)
    return {
        "meta": meta, "requests": len(rows), "errors": [{"phase": r["phase"], "query_id": r["query_id"], "status": r["status"],
                                                          "error": r["error"]} for r in errors],
        "first_request": None if not first else {k: first[k] for k in ("phase", "query_id", "status", "first_event_s",
                                                                      "first_stage_s", "answer_s", "usd", "stop", "steps", "model")},
        "models": sorted({r["model"] for r in rows if r["model"]}),
        "streamed": {"first_text_s": lat([r["first_text_s"] for r in streamed]),
                     "done_s": lat([r["done_s"] for r in streamed])},
        "attempted_usd_per_1000": None if attempted_usd is None else attempted_usd * 1000,
        "uncached": {**block(unc), "n": len(unc), "stop": _count(unc, "stop"), "usd_per_request": unc_usd,
                     "usd_per_1000": None if unc_usd is None else unc_usd * 1000,
                     "tokens_in": _mean([r["tokens_in"] for r in unc]), "tokens_out": _mean([r["tokens_out"] for r in unc]),
                     "steps": _mean([r["steps"] for r in unc])},
        "uncached_by_pass": by_pass, "stages_ms_uncached": stages, "outside_stages_ms": {"mean": statistics.fmean(outside) if outside else None,
                                                           "p50": pct(outside, 50)},
        "mix": {"n": len(mix), "hit_rate": hit_rate, "all": block(mix), "hits": block(mix_hit), "misses": block(mix_miss),
                "usd_per_request": mix_usd, "usd_per_1000": None if mix_usd is None else mix_usd * 1000,
                "stop": _count(mix, "stop")},
        "saving": {
            "cost_pct": None if not unc_usd or mix_usd is None else 100 * (1 - mix_usd / unc_usd),
            "mean_latency_pct": None if not unc or not mix else 100 * (1 - statistics.fmean(r["answer_s"] for r in mix)
                                                                       / statistics.fmean(r["answer_s"] for r in unc)),
            "needed_hit_rate_for_minus_30": NEEDED_HIT_RATE_FOR_MINUS_30},
        "cache_correctness": {"repeats": len(repeats), "hits": len(same), "hit_answer_identical": sum(same),
                              "repeats_not_cached_query_ids": not_cached},
    }


def _count(rs: list[dict], key: str) -> dict:
    out: dict = {}
    for r in rs:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


def _mean(vals: list) -> float | None:
    vals = [v for v in vals if v is not None]
    return statistics.fmean(vals) if vals else None


def f(x, nd=2, unit="") -> str:
    return "n/a" if x is None else f"{x:.{nd}f}{unit}"


def pc(x) -> str:
    return "n/a" if x is None else f"{x:.1f} %"


def render(a: dict) -> str:
    m, u, mx = a["meta"], a["uncached"], a["mix"]
    L: list[str] = []
    L += [f"## Benchmark `{m['tag']}` ({m['started']}, code `{m['git_head']}`)", "",
          f"Model(s): {', '.join(a['models']) or 'n/a'} · profile `{m['health'].get('model_profile')}` · workload: {m['workload']} · "
          f"{m['passes']} uncached pass(es) + 1 mix · {a['requests']} requests · errors: {len(a['errors'])}", ""]
    if m.get("service_note"):
        L += [f"Service settings: {m['service_note']}", ""]
    if m.get("price_note"):
        L += [f"Prices: {m['price_note']}", ""]
    fr = a["first_request"]
    if fr:
        L += ["### Cold start: the very first request of the run (reported apart, not in the statistics below)", "",
              "| query | first event s | first stage s | answer s | usd | stop | steps |", "|---|---|---|---|---|---|---|",
              f"| {fr['query_id']} | {f(fr['first_event_s'], 3)} | {f(fr['first_stage_s'], 3)} | {f(fr['answer_s'], 3)} | "
              f"{fr['usd']} | {fr['stop']} | {fr['steps']} |", ""]
    L += ["### Latency (seconds, client side, one request at a time)", "",
          "| group | n | first event p50 | first stage p50 | answer p50 | answer p95 | answer p99 | answer mean | max |",
          "|---|---|---|---|---|---|---|---|---|"]
    for name, b in (("uncached (cache cleared before each pass)", u), ("mix: all", mx["all"]), ("mix: cache hits", mx["hits"]),
                    ("mix: cache misses", mx["misses"])):
        ans = b["answer_s"]
        L.append(f"| {name} | {ans['n']} | {f(b['first_event_s']['p50'], 3)} | {f(b['first_stage_s']['p50'], 3)} | {f(ans['p50'], 3)} | "
                 f"{f(ans['p95'], 3)} | {f(ans['p99'], 3)} | {f(ans['mean'], 3)} | {f(ans['max'], 3)} |")
    L += ["", "The final answer time is measured at the `answer` SSE event.", ""]
    if a["streamed"]["first_text_s"]["n"]:
        first_text, done = a["streamed"]["first_text_s"], a["streamed"]["done_s"]
        L += ["### Incremental answer timing (seconds, steady state)", "",
              "| Measure | Samples | p50 | p95 |", "|---|---:|---:|---:|",
              f"| First visible text | {first_text['n']} | {f(first_text['p50'], 3)} | {f(first_text['p95'], 3)} |",
              f"| Completion event | {done['n']} | {f(done['p50'], 3)} | {f(done['p95'], 3)} |", ""]
    else:
        L += ["The steady-state sample recorded no token streaming.", ""]
    L += ["### Uncached, pass by pass (the first request of the run is left out of pass 1)", "",
          "| pass | n | answer p50 s | answer mean s | retrieval mean ms | usd / request |", "|---|---|---|---|---|---|"]
    for n_pass, b in a["uncached_by_pass"].items():
        L.append(f"| {n_pass} | {b['n']} | {f(b['answer_p50'], 3)} | {f(b['answer_mean'], 3)} | {f(b['retrieval_ms_mean'], 1)} | {f(b['usd_mean'], 5)} |")
    L += ["", "Pass 1 sees every question for the first time: the query embeddings are computed and written to the embedding cache "
          "(Part 2), so its retrieval time is higher than in later passes; a real new question pays that too.", ""]
    L += ["### Where the time goes: uncached requests (server side, ms, from the agent trace)", "",
          "| stage | mean | p50 | p95 | share of the mean answer time |", "|---|---|---|---|---|"]
    total = (u["answer_s"]["mean"] or 0) * 1000
    for s in STAGES:
        v = a["stages_ms_uncached"][s]
        share = f"{100 * v['mean'] / total:.1f} %" if v["mean"] is not None and total else "n/a"
        L.append(f"| {s} | {f(v['mean'], 1)} | {f(v['p50'], 1)} | {f(v['p95'], 1)} | {share} |")
    o = a["outside_stages_ms"]
    L.append(f"| outside the stages (HTTP, auth, rate limit, memory read, SSE) | {f(o['mean'], 1)} | {f(o['p50'], 1)} | | "
             f"{(f'{100 * o['mean'] / total:.1f} %' if o['mean'] is not None and total else 'n/a')} |")
    L += ["", "`retrieval` = `search_corpus` calls; the query embedding (a local ONNX model, no API cost) runs inside it. "
          "There is no rerank and no judge in the agent path, so there is no such stage.", ""]
    L += ["### Cost from real usage", "",
          "| | requests | usd / request | usd / 1000 requests | tokens in | tokens out | model calls |", "|---|---|---|---|---|---|---|",
          f"| uncached | {u['n']} | {f(u['usd_per_request'], 5)} | {f(u['usd_per_1000'], 2)} | {f(u['tokens_in'], 0)} | "
          f"{f(u['tokens_out'], 0)} | {f(u['steps'], 2)} |",
          f"| mix (cache on) | {mx['n']} | {f(mx['usd_per_request'], 5)} | {f(mx['usd_per_1000'], 2)} | | | |", ""]
    L += [f"USD per 1,000 attempted requests (including the first request and failures) "
          f"**{f(a['attempted_usd_per_1000'], 2)}**, across {a['requests']} attempts. "
          "This figure is unavailable if any attempt has unknown cost.", ""]
    sv = a["saving"]
    L += [f"Mix hit rate **{pc(100 * mx['hit_rate'] if mx['hit_rate'] is not None else None)}**; cost saving vs uncached "
          f"**{pc(sv['cost_pct'])}**; mean answer time saving **{pc(sv['mean_latency_pct'])}**. "
          f"A 30 % cost cut needs a hit rate of about {int(100 * sv['needed_hit_rate_for_minus_30'])} % (cost per request scales with the share of misses).", ""]
    cc = a["cache_correctness"]
    L += ["### Cache correctness in the mix", "",
          f"Repeats: {cc['repeats']}; served from the cache: {cc['hits']}; of those, the answer text identical to the first answer: "
          f"{cc['hit_answer_identical']}. Repeats that were NOT cached (the answer was not cacheable: limit stop, pending action, "
          f"failed tool): {', '.join(cc['repeats_not_cached_query_ids']) or 'none'}.", ""]
    L += [f"Stop reasons, uncached: {u['stop']}; mix: {mx['stop']}.", ""]
    if a["errors"]:
        L += ["### Errors", "", *[f"- {e['phase']} {e['query_id']}: status {e['status']} {e['error']}" for e in a["errors"]], ""]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        raise SystemExit("usage: python3 -m bench.report <tag>")
    d = RESULTS_DIR / argv[0]
    meta, rows = load(d)
    a = analyse(meta, rows)
    (d / "tables.json").write_text(json.dumps(a, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    (d / "tables.md").write_text(render(a), encoding="utf-8")
    print(render(a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
