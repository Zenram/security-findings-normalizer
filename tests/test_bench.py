"""HW4 step 2: the benchmark runner and its report, against the real app with fakeredis and the fake model (no key, no network)."""

from __future__ import annotations

import json

import fakeredis
import httpx
import pytest

import bench.report as report
import bench.run_bench as bench
from tests.service_helpers import KEY_SECURITY, make_client, make_settings


def shared_redis():
    """One fake Redis server shared by the app (async) and the flush function (sync)."""
    server = fakeredis.FakeServer()
    factory = lambda _url: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)    # noqa: E731

    def flush() -> int:
        r = fakeredis.FakeRedis(server=server, decode_responses=True)
        keys = list(r.scan_iter("ans:*"))
        for k in keys:
            r.delete(k)
        return len(keys)
    return factory, flush


def queries(n=4):
    return [{"id": f"q{i}", "question": f"question number {i}"} for i in range(n)]


def run_bench(tmp_path, n=4, passes=2, copies=2, max_usd=3.0, **settings):
    factory, flush = shared_redis()
    out = tmp_path / "requests.jsonl"
    with make_client(make_settings(rate_limit_requests=1000, **settings), redis_factory=factory) as client:
        rows = bench.run(client, KEY_SECURITY, queries(n), flush, passes=passes, copies=copies, seed=3, out_file=out,
                         max_usd=max_usd, log=lambda s: None)
    return rows, out


def test_the_mix_sends_every_query_the_declared_number_of_times_in_a_seeded_order():
    qs = queries(5)
    a, b = bench.mix_order(qs, 2, seed=1), bench.mix_order(qs, 2, seed=1)
    assert a == b and a != bench.mix_order(qs, 2, seed=2)
    assert sorted(q["id"] for q in a) == sorted(q["id"] for q in qs for _ in range(2))


def test_the_benchmark_queries_are_20_distinct_questions_from_the_task_file():
    qs = bench.load_queries()
    assert len(qs) == 20 and len({q["question"] for q in qs}) == 20


def test_uncached_passes_never_hit_the_cache_and_the_mix_hits_exactly_the_repeats(tmp_path):
    rows, out = run_bench(tmp_path, n=4, passes=2)
    unc = [r for r in rows if r["phase"] == "uncached"]
    mix = [r for r in rows if r["phase"] == "mix"]
    assert len(unc) == 8 and all(r["cache"] == "miss" for r in unc)       # the cache was cleared before each pass
    assert len(mix) == 8 and sum(r["cache"] == "hit" for r in mix) == 4   # 50 % repeats by construction
    assert rows[0]["first_request"] and not any(r["first_request"] for r in rows[1:])
    assert len(out.read_text().splitlines()) == 16                         # one line per request, saved as it goes


def test_every_row_has_timings_and_a_miss_has_all_stages_a_hit_only_the_cache(tmp_path):
    rows, _ = run_bench(tmp_path, n=2, passes=1)
    for r in rows:
        assert r["status"] == 200 and r["first_event_s"] <= r["answer_s"] <= r["done_s"]
        assert r["text_deltas"] == 0 and r["first_text_s"] == r["answer_s"]
    miss = next(r for r in rows if r["cache"] == "miss")
    hit = next(r for r in rows if r["cache"] == "hit")
    assert miss["tool_statuses"] == [] and miss["tools"] == []
    assert set(miss["stages_ms"]) == set(report.STAGES) | {"guard"} and set(hit["stages_ms"]) == {"guard", "cache"}
    assert hit["usd"] == 0.0 and hit["tokens_in"] == 0 and hit["answer_sha"] == next(
        r for r in rows if r["phase"] == "mix" and r["query_id"] == hit["query_id"])["answer_sha"]


def test_first_visible_text_is_measured_from_the_first_nonempty_delta():
    events = (
        ("start", {"trace_id": "demo-trace"}),
        ("stage", {"stage": "model", "status": "start"}),
        ("answer_delta", {"text": " "}),
        ("answer_delta", {"text": "First."}),
        ("answer_delta", {"text": " Second."}),
        ("answer", {"answer": "First. Second."}),
        ("done", {"trace_id": "demo-trace"}),
    )
    body = "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    with httpx.Client(base_url="http://testserver", transport=transport) as client:
        rec = bench.ask_stream(client, KEY_SECURITY, "test prompt")
    assert rec["trace_id"] == "demo-trace"
    assert rec["text_deltas"] == 2
    assert rec["first_event_s"] <= rec["first_stage_s"] <= rec["first_text_s"] < rec["answer_s"] <= rec["done_s"]


def test_a_429_stops_the_run_with_a_clear_message(tmp_path):
    factory, flush = shared_redis()
    with make_client(make_settings(rate_limit_requests=2), redis_factory=factory) as client:
        with pytest.raises(SystemExit, match="RATE_LIMIT_REQUESTS"):
            bench.run(client, KEY_SECURITY, queries(4), flush, passes=1, copies=2, seed=1,
                      out_file=tmp_path / "r.jsonl", max_usd=1, log=lambda s: None)
    assert (tmp_path / "r.jsonl").exists()                                 # what was measured before is kept


def test_the_cost_cap_stops_the_run(monkeypatch, tmp_path):
    orig = bench.to_row

    def pricey(*a, **k):
        row = orig(*a, **k)
        row["usd"] = 1.0
        return row
    monkeypatch.setattr(bench, "to_row", pricey)
    factory, flush = shared_redis()
    with make_client(make_settings(rate_limit_requests=1000), redis_factory=factory) as client:
        with pytest.raises(SystemExit, match="STOPPED"):
            bench.run(client, KEY_SECURITY, queries(4), flush, passes=1, copies=2, seed=1,
                      out_file=tmp_path / "r.jsonl", max_usd=1.5, log=lambda s: None)


def test_the_report_numbers_follow_from_the_rows(tmp_path):
    rows, _ = run_bench(tmp_path, n=4, passes=2)
    for r in rows:                                                          # fixed prices: the fake model costs $0
        r["usd"] = 0.0 if r["cache"] == "hit" else 0.02
    d = tmp_path / "res"
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({"tag": "t", "started": "x", "git_head": "g", "health": {"model_profile": "fake"},
                                             "passes": 2, "workload": "w", "price_note": "", "service_note": ""}))
    (d / "requests.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    a = report.analyse(*report.load(d))
    assert a["requests"] == 16 and a["uncached"]["n"] == 7                  # the first request is reported apart
    assert a["first_request"]["query_id"] == "q0"
    assert a["mix"]["hit_rate"] == 0.5 and a["mix"]["usd_per_request"] == pytest.approx(0.01)
    assert a["saving"]["cost_pct"] == pytest.approx(50.0)
    assert a["cache_correctness"] == {"repeats": 4, "hits": 4, "hit_answer_identical": 4, "repeats_not_cached_query_ids": []}
    text = report.render(a)
    assert "Cold start" in text and "no token streaming" in text and "no rerank and no judge" in text


def test_percentiles_interpolate_and_handle_empty_input():
    assert report.pct([1, 2, 3, 4], 50) == 2.5 and report.pct([1, 2, 3, 4], 100) == 4 and report.pct([], 50) is None
    assert report.pct([5.0], 99) == 5.0
