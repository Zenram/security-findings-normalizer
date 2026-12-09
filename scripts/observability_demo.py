"""Shows the observability of a RUNNING service: sends requests, saves /metrics. Free (use MODEL_PROFILE=fake).

Env used here: DEMO_API_KEY (an entry of SERVICE_API_KEYS), DEMO_URL (default http://127.0.0.1:8000).
Usage:  python3 scripts/observability_demo.py --out results/observability/<name> [--requests 12] [--pii]
The logs themselves are copied out of the container by the caller (see results/observability/README.md).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

PII_QUESTION = "My phone is +380 50 123 45 67 and my e-mail is anna.koval@corp-example.com: which findings are open?"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="folder for the saved /metrics answers")
    ap.add_argument("--requests", type=int, default=12, help="distinct questions to send")
    ap.add_argument("--pii", action="store_true", help="also send one question with personal data")
    args = ap.parse_args()
    key, url = os.environ.get("DEMO_API_KEY", ""), os.environ.get("DEMO_URL", "http://127.0.0.1:8000")
    if not key:
        print("set DEMO_API_KEY to a key from SERVICE_API_KEYS", file=sys.stderr)
        return 2
    headers = {"X-API-Key": key}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    codes: list[int] = []
    with httpx.Client(base_url=url, headers=headers, timeout=120) as c:
        (out / "metrics_before.json").write_text(json.dumps(c.get("/metrics").json(), indent=2) + "\n")
        questions = [f"Observability demo question number {i}" for i in range(args.requests)]
        questions += [PII_QUESTION] if args.pii else []
        for q in questions:
            codes.append(c.post("/ask", json={"question": q}).status_code)
        metrics = c.get("/metrics").json()
        (out / "metrics_after.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False) + "\n")
    print("status codes:", {code: codes.count(code) for code in sorted(set(codes))})
    for a in metrics["alerts"]:
        print(("FIRING " if a["firing"] else "quiet  ") + a["name"] + ": " + a["detail"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
