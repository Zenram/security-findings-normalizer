#!/usr/bin/env python3
"""Fail if any commit in a range has an identity this repo does not allow.

    python3 scripts/check_commit_identity.py <rev> [<rev> ...]       # args go to `git log`
    python3 scripts/check_commit_identity.py origin/master..HEAD
    python3 scripts/check_commit_identity.py HEAD --not --remotes    # commits not on any remote yet

Policy:
  committer  must be EXACTLY the repo owner's GitHub noreply address
             (override with EXPECTED_COMMITTER_EMAIL). One exception: a MERGE commit may be
             committed by GitHub's web interface (`noreply@github.com`).
  author     must be a GitHub noreply address (`...@users.noreply.github.com`).

Why: a private, employer or machine generated mailbox must never reach history. The check
reads the real commit data, so it cannot be bypassed by GIT_AUTHOR_EMAIL / GIT_COMMITTER_EMAIL,
unlike a hook that only reads `git config user.email`.

Output never prints an email address: CI logs of a public repository are public.
Used by `.github/workflows/commit-identity.yml` and by the local pre-push hook.
"""

from __future__ import annotations

import os
import subprocess
import sys

EXPECTED_COMMITTER = os.environ.get("EXPECTED_COMMITTER_EMAIL", "37214410+Zenram@users.noreply.github.com")
GITHUB_WEB_COMMITTER = "noreply@github.com"
NOREPLY_SUFFIX = "@users.noreply.github.com"

_SEP = "\x1f"
_FORMAT = _SEP.join(["%H", "%P", "%ae", "%ce", "%s"])


def problems_for(author: str, committer: str, n_parents: int) -> list[str]:
    out = []
    committer, author = committer.strip().lower(), author.strip().lower()
    web_merge = n_parents > 1 and committer == GITHUB_WEB_COMMITTER
    if committer != EXPECTED_COMMITTER.lower() and not web_merge:
        out.append("committer is not the repo owner's GitHub noreply identity")
    if not author.endswith(NOREPLY_SUFFIX):
        out.append("author is not a GitHub noreply address")
    return out


def check(revs: list[str], cwd: str | None = None) -> list[tuple[str, str, list[str]]]:
    """[(short_sha, subject, problems)] for every offending commit in `revs`."""
    res = subprocess.run(["git", "log", f"--format={_FORMAT}", *revs], cwd=cwd,
                         capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"git log failed for {revs}: {res.stderr.strip()[:300]}")
    bad = []
    for line in res.stdout.splitlines():
        sha, parents, author, committer, subject = line.split(_SEP, 4)
        probs = problems_for(author, committer, len(parents.split()))
        if probs:
            bad.append((sha[:10], subject[:70], probs))
    return bad


def main(argv: list[str]) -> int:
    revs = argv[1:]
    if not revs:
        print(__doc__)
        return 2
    try:
        bad = check(revs)
    except RuntimeError as e:
        print(f"commit identity check could not run: {e}", file=sys.stderr)
        return 2
    if not bad:
        print("commit identity check: OK")
        return 0
    print(f"commit identity check: {len(bad)} commit(s) with a disallowed identity "
          f"(addresses are not printed on purpose):", file=sys.stderr)
    for sha, subject, probs in bad:
        print(f"  {sha}  {subject}", file=sys.stderr)
        for p in probs:
            print(f"      - {p}", file=sys.stderr)
    print("\nFix: git config user.email '37214410+Zenram@users.noreply.github.com' and make sure no "
          "GIT_AUTHOR_EMAIL / GIT_COMMITTER_EMAIL is exported, then rewrite ONLY the new local commits "
          "(for example `git rebase -r <base> --exec \"git commit --amend --no-edit --reset-author\"`).",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
