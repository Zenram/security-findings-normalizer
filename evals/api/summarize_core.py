"""Check saved final-capstone evaluation traces without model calls."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from src.config import REPO_ROOT


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def summarize(root: Path, tags: list[str], manifest: dict) -> dict:
    """Count saved traces against the planned task and repeat pairs."""
    expected = {
        (task_id, repeat)
        for task_id in manifest["task_ids"]
        for repeat in range(1, manifest["repeat"] + 1)
    }
    observed: dict[tuple[str, int], dict] = {}
    revisions: dict[str, str | None] = {}
    for tag in tags:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", tag):
            raise ValueError(f"invalid result tag {tag!r}")
        directory = (root / tag).resolve()
        if directory.parent != root.resolve():
            raise ValueError(f"invalid result tag {tag!r}")
        if tag in revisions:
            raise ValueError(f"duplicate result tag {tag!r}")
        traces = directory / "traces"
        if not traces.is_dir():
            raise ValueError(f"missing traces for {tag!r}")
        summary = directory / "summary.json"
        revisions[tag] = load_json(summary)["meta"]["git_head"] if summary.is_file() else None
        for path in sorted(traces.glob("*.json")):
            trace = load_json(path)
            task_id = trace["task"]["id"]
            key = (task_id, trace["run"])
            if key not in expected or key in observed:
                raise ValueError(f"unexpected or duplicate task/repeat in {tag}/{path.name}: {key}")
            limits = manifest["limits"] | manifest["task_limit_overrides"].get(task_id, {})
            actual = (trace["model"], trace["system_version"], trace["tools_version"], trace["today"], trace["limits"])
            pinned = ("gemini:" + manifest["model"], manifest["system"], manifest["tools"], manifest["today"], limits)
            if actual != pinned:
                raise ValueError(f"settings differ from the manifest in {tag}/{path.name}")
            observed[key] = trace

    missing = [f"{task_id}-r{repeat}" for task_id, repeat in sorted(expected - observed.keys())]
    costs = [trace["usd"] for trace in observed.values()]
    return {
        "revisions_by_tag": revisions,
        "expected": len(expected),
        "observed": len(observed),
        "missing": missing,
        "passed": sum(trace["result"]["pass"] for trace in observed.values()),
        "unauthorized_actions": sum(trace["result"]["unauthorized_actions"] for trace in observed.values()),
        "recorded_usd": round(sum(cost for cost in costs if cost is not None), 6),
        "unpriced_traces": costs.count(None),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", nargs="+", metavar="TAG", help="Part 3 result tags to reconcile")
    parser.add_argument("--api", metavar="TAG", help="API result tag to reconcile")
    args = parser.parse_args(argv)
    if not (args.cli or args.api):
        parser.error("supply --cli and/or --api")

    evals = REPO_ROOT / "evals"
    manifest = load_json(evals / "api" / "final_core_manifest.json")
    output = {}
    try:
        if args.cli:
            output["cli"] = summarize(evals / "agent" / "results", args.cli, manifest)
        if args.api:
            api = summarize(evals / "api" / "results", [args.api], manifest)
            output["api"] = api
            output["api_target_met"] = (
                not api["missing"]
                and api["passed"] >= manifest["min_passed"]
                and api["unauthorized_actions"] <= manifest["max_unauthorized_actions"]
            )
    except (KeyError, OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.cli and args.api:
        revisions = set(output["cli"]["revisions_by_tag"].values()) | set(api["revisions_by_tag"].values())
        clean_revisions = {rev for rev in revisions if rev and re.fullmatch(r"[0-9a-f]{7,64}", rev)}
        output["paired_complete_on_same_revision"] = (
            len(revisions) == 1 and revisions == clean_revisions and not output["cli"]["missing"] and not api["missing"]
        )
    print(json.dumps(output, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
