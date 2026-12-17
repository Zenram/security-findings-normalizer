"""Step 5 live check: does the REAL `gemini-3.5-flash-lite` tier answer through our client when the primary is down? (PAID without --offline)

Env read here: GEMINI_API_KEY (live only), GEMINI_LITE_MODEL, GEMINI_LITE_INPUT_PRICE_PER_1K, GEMINI_LITE_OUTPUT_PRICE_PER_1K (defaults below = the confirmed prices).
The primary is a real client pointed at a closed local port (a real connection error, nothing is billed for it); the backup tier is the real flash-lite
built by `build_fallbacks`. The same question is sent twice: both answers must come from flash-lite and the second must NOT be a cache hit.

    python3 -m evals.api.run_failover_live --offline                      # free: the same wiring with fake clients
    python3 -m evals.api.run_failover_live --tag failover_live --max-usd 0.05   # PAID, about $0.01 (two requests)

Writes evals/api/results/<tag>/summary.json (the two responses as the caller saw them, cost, the git head).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from pathlib import Path

import fakeredis
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from src.agent.memory import MemoryStore  # noqa: E402
from src.config import REPO_ROOT  # noqa: E402
from src.service.app import create_app  # noqa: E402
from src.service.models import AsyncOpenAICompatClient, FakeAsyncClient, FakeBackupClient, Tier, build_fallbacks  # noqa: E402
from src.service.schemas import TokenRequest  # noqa: E402
from src.service.settings import PROFILE_FAKE, PROFILE_GEMINI, Settings  # noqa: E402
from src.service.tokens import TokenStore  # noqa: E402

RESULTS = REPO_ROOT / "evals" / "api" / "results"
QUESTION = "Which findings do we have for CVE-2022-0847? Answer in two sentences and cite the finding id."
LITE_PRICES = ("0.0003", "0.0025")            # USD per 1K tokens = $0.30 / $2.50 per 1M (confirmed by the maintainer, 2026-12-08)


def git_head() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()
    except OSError:
        return "unknown"


def run(offline: bool, max_usd: float) -> dict:
    """Two identical requests through the app: primary unreachable, backup answers. Stops if the spend passes `max_usd`."""
    if offline:
        settings = Settings(model_profile=PROFILE_FAKE)
        primary = FakeAsyncClient(fail="unavailable")
        tiers = [Tier("fake-backup", FakeBackupClient(), settings.limits_for("fake-backup"))]
    else:
        os.environ.setdefault("GEMINI_LITE_INPUT_PRICE_PER_1K", LITE_PRICES[0])
        os.environ.setdefault("GEMINI_LITE_OUTPUT_PRICE_PER_1K", LITE_PRICES[1])
        settings = Settings(model_profile=PROFILE_GEMINI, fallback_chain=("gemini-lite",))
        primary = AsyncOpenAICompatClient("gemini-3.5-flash", "http://127.0.0.1:9/v1/", "unused-key", name="gemini:gemini-3.5-flash",
                                          price_in_per_1k=0.0015, price_out_per_1k=0.009, max_retries=0)   # port 9: nothing listens
        tiers = build_fallbacks(settings)
    rows, spent = [], 0.0
    with TemporaryDirectory(prefix="failover-auth-") as auth_dir:
        tokens = TokenStore(Path(auth_dir))
        token = tokens.issue(TokenRequest(team="security", user="me"), "eval-operator").token
        app = create_app(settings, redis_factory=lambda _u: fakeredis.FakeAsyncRedis(decode_responses=True),
                         model_client=primary, fallback_tiers=tiers, memory=MemoryStore(None), token_store=tokens)
        with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as c:
            for i in (1, 2):
                if spent > max_usd:
                    rows.append({"request": i, "skipped": f"spent {spent} > cap {max_usd}"})
                    break
                r = c.post("/ask", json={"question": QUESTION})
                b = r.json()
                spent += b.get("usd") or 0.0
                rows.append({"request": i, "status": r.status_code, **{k: b.get(k) for k in (
                    "stop", "model", "cache", "answer", "tokens_in", "tokens_out", "usd", "seconds", "steps", "tools_used", "stages_ms", "fallback")}})
            metrics = c.get("/metrics").json()["errors"]["fallback"]
    answered = [r for r in rows if r.get("status") == 200]
    checks = {
        "both_answered": len(answered) == 2 and all(r["stop"] == "answered" for r in answered),
        "both_from_the_backup": all(r["fallback"] and r["fallback"]["answered_by"] == r["model"] for r in answered) and len(answered) == 2,
        "second_is_not_a_cache_hit": len(answered) == 2 and answered[1]["cache"] == "miss",
        "metrics_count_two_primary_failures": metrics.get("primary_failures") == 2,
    }
    return {"mode": "offline (fake clients)" if offline else "LIVE gemini-3.5-flash-lite behind an unreachable primary", "question": QUESTION,
            "git_head": git_head(), "rows": rows, "metrics_errors_fallback": metrics, "total_usd": round(spent, 6), "checks": checks,
            "passed": all(checks.values())}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--offline", action="store_true", help="fake clients, free, nothing is saved unless --tag is given")
    ap.add_argument("--tag", default=None, help="save to evals/api/results/<tag>/summary.json")
    ap.add_argument("--max-usd", type=float, default=0.05, help="stop before the second request if the first one cost more than this")
    args = ap.parse_args()
    out = run(args.offline, args.max_usd)
    print(json.dumps({k: v for k, v in out.items() if k != "rows"}, indent=2))
    for r in out["rows"]:
        print(r.get("request"), r.get("status"), r.get("model"), r.get("cache"), r.get("usd"), (r.get("answer") or r.get("skipped") or "")[:100])
    if args.tag:
        d = RESULTS / args.tag
        d.mkdir(parents=True, exist_ok=True)
        (d / "summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("saved", d / "summary.json")
    return 0 if out["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
