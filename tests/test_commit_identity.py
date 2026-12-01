"""The commit identity guard: the shared script, the pre-commit hook and the pre-push hook.
Everything runs in throwaway git repositories; the real repo's config and history are not touched."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_commit_identity.py"
HOOKS = ROOT / ".githooks"

OK = "37214410+Zenram@users.noreply.github.com"
OTHER_NOREPLY = "12345+someone@users.noreply.github.com"
PRIVATE = "person@example.com"
WEB = "noreply@github.com"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(cwd, *args, env=None, check=True):
    e = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    e.update(env or {})
    return subprocess.run(["git", *args], cwd=cwd, env=e, capture_output=True, text=True, check=check)


def commit(cwd, name, author, committer, msg="c", parents_merge=None):
    (Path(cwd) / f"{name}.txt").write_text(name)
    git(cwd, "add", "-A")
    env = {"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": author, "GIT_COMMITTER_NAME": "C", "GIT_COMMITTER_EMAIL": committer}
    git(cwd, "commit", "-q", "--no-verify", "-m", msg, env=env)
    return git(cwd, "rev-parse", "HEAD").stdout.strip()


def run_script(cwd, *revs):
    return subprocess.run([sys.executable, str(SCRIPT), *revs], cwd=cwd, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "T")
    git(tmp_path, "config", "user.email", OK)
    return tmp_path


# ------------------------------------------------------------------ the shared script

def test_owner_identity_passes(repo):
    commit(repo, "a", OK, OK)
    r = run_script(repo, "HEAD")
    assert r.returncode == 0 and "OK" in r.stdout


@pytest.mark.parametrize("author,committer,why", [
    (OK, PRIVATE, "committer"),                  # committer is a private mailbox
    (PRIVATE, OK, "author"),                     # author is a private mailbox
    (OK, OTHER_NOREPLY, "committer"),            # a different noreply is NOT the owner: "just that user"
    (OK, WEB, "committer"),                      # GitHub web identity is only allowed on merge commits
    (PRIVATE, PRIVATE, "both"),
])
def test_disallowed_identities_fail(repo, author, committer, why):
    commit(repo, "a", author, committer)
    r = run_script(repo, "HEAD")
    assert r.returncode == 1
    if why in ("committer", "both"):
        assert "committer is not" in r.stderr
    if why in ("author", "both"):
        assert "author is not" in r.stderr


def test_other_noreply_author_is_fine_when_committer_is_the_owner(repo):
    commit(repo, "a", OTHER_NOREPLY, OK)
    assert run_script(repo, "HEAD").returncode == 0


def test_output_never_prints_an_email_address(repo):
    commit(repo, "a", PRIVATE, PRIVATE, msg="subject line")
    r = run_script(repo, "HEAD")
    assert r.returncode == 1 and "subject line" in r.stderr
    assert "example.com" not in r.stdout + r.stderr and "@" not in r.stderr.split("Fix:")[0]


def test_github_web_committer_is_allowed_only_on_merge_commits(repo):
    base = commit(repo, "base", OK, OK)
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side", OK, OK)
    git(repo, "checkout", "-q", "main")
    commit(repo, "main2", OK, OK)
    env = {"GIT_AUTHOR_NAME": "G", "GIT_AUTHOR_EMAIL": OK, "GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": WEB}
    git(repo, "merge", "-q", "--no-ff", "--no-verify", "-m", "Merge pull request", "side", env=env)
    assert run_script(repo, f"{base}..HEAD").returncode == 0        # merge by the web UI: allowed
    commit(repo, "plain", OK, WEB)                                   # same committer on a normal commit: refused
    assert run_script(repo, "HEAD~1..HEAD").returncode == 1


def test_only_the_requested_range_is_checked(repo):
    old = commit(repo, "old", PRIVATE, PRIVATE)                      # history that already exists elsewhere
    commit(repo, "new", OK, OK)
    assert run_script(repo, f"{old}..HEAD").returncode == 0
    assert run_script(repo, "HEAD").returncode == 1


def test_no_arguments_and_bad_range_are_errors_not_passes(repo):
    commit(repo, "a", OK, OK)
    assert run_script(repo).returncode == 2
    assert run_script(repo, "no-such-rev..HEAD").returncode == 2


def test_expected_committer_can_be_overridden_by_env(repo, monkeypatch):
    commit(repo, "a", OTHER_NOREPLY, OTHER_NOREPLY)
    env = {**os.environ, "EXPECTED_COMMITTER_EMAIL": OTHER_NOREPLY}
    r = subprocess.run([sys.executable, str(SCRIPT), "HEAD"], cwd=repo, capture_output=True, text=True, env=env)
    assert r.returncode == 0


# ------------------------------------------------------------------ pre-commit hook

def install_hooks(repo):
    # `.githooks/` is untracked on purpose (local, never committed), so a clean checkout such as CI does not
    # have it. The hook tests need the real files, so they are skipped there instead of failing. The shared
    # script (the actual rule set, tracked) is still tested everywhere by the tests above.
    missing = [h for h in ("pre-commit", "pre-push") if not (HOOKS / h).is_file()]
    if missing:
        pytest.skip(f"local hook(s) {missing} are not in this checkout (.githooks/ is untracked by design)")
    hooks = repo / ".githooks"
    hooks.mkdir()
    for h in ("pre-commit", "pre-push"):
        shutil.copy(HOOKS / h, hooks / h)
        (hooks / h).chmod(0o755)
    (repo / "scripts").mkdir()
    shutil.copy(SCRIPT, repo / "scripts" / "check_commit_identity.py")
    git(repo, "config", "core.hooksPath", ".githooks")


def try_commit(repo, env=None, author_env=None):
    (repo / "x.txt").write_text(str(len(list(repo.iterdir()))) + str(env))
    git(repo, "add", "x.txt")
    return git(repo, "commit", "-q", "-m", "m", env=env, check=False)


def test_pre_commit_allows_the_owner_identity(repo):
    install_hooks(repo)
    assert try_commit(repo).returncode == 0


def test_pre_commit_blocks_a_private_config_email(repo):
    install_hooks(repo)
    git(repo, "config", "user.email", PRIVATE)
    r = try_commit(repo)
    assert r.returncode != 0 and "BLOCKED" in r.stderr and "example.com" not in r.stderr


def test_pre_commit_blocks_the_env_var_bypass_that_the_old_hook_missed(repo):
    install_hooks(repo)                                              # config says OK ...
    r = try_commit(repo, env={"GIT_AUTHOR_EMAIL": PRIVATE, "GIT_COMMITTER_EMAIL": PRIVATE})   # ... env says otherwise
    assert r.returncode != 0 and "BLOCKED" in r.stderr


def test_pre_commit_requires_the_exact_owner_as_committer(repo):
    install_hooks(repo)
    git(repo, "config", "user.email", OTHER_NOREPLY)                 # a noreply, but not the owner
    assert try_commit(repo).returncode != 0


# ------------------------------------------------------------------ pre-push hook

@pytest.fixture
def pushable(repo, tmp_path_factory):
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "-q", "--bare", "-b", "main")
    git(repo, "remote", "add", "origin", str(remote))
    commit(repo, "seed", OK, OK)
    git(repo, "push", "-q", "origin", "main")                        # before hooks exist: seeds the remote
    install_hooks(repo)
    return repo, remote


def test_pre_push_allows_clean_new_commits(pushable):
    repo, _ = pushable
    commit(repo, "n1", OK, OK)
    r = git(repo, "push", "origin", "main", check=False)
    assert r.returncode == 0, r.stderr


def test_pre_push_blocks_a_commit_made_with_the_wrong_committer_even_with_no_verify(pushable):
    repo, remote = pushable
    sha = commit(repo, "bad", OK, PRIVATE)                           # commit() already uses --no-verify
    r = git(repo, "push", "origin", "main", check=False)
    assert r.returncode != 0 and "BLOCKED" in r.stderr and "example.com" not in r.stderr
    assert sha not in git(remote, "rev-list", "--all").stdout        # nothing reached the remote


def test_pre_push_checks_every_commit_of_a_new_branch_not_only_the_tip(pushable):
    repo, remote = pushable
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "f1", OK, PRIVATE)                                  # bad commit in the middle
    commit(repo, "f2", OK, OK)
    r = git(repo, "push", "origin", "feature", check=False)
    assert r.returncode != 0 and "committer is not" in r.stderr
    assert "feature" not in git(remote, "branch").stdout


def test_pre_push_does_not_recheck_history_already_on_the_remote(pushable):
    repo, _ = pushable
    git(repo, "checkout", "-q", "-b", "old")
    commit(repo, "legacy", PRIVATE, PRIVATE)                         # imagine this is pre-existing history ...
    git(repo, "push", "--no-verify", "-q", "origin", "old")          # ... that is already on the remote
    git(repo, "checkout", "-q", "-b", "next")
    commit(repo, "fresh", OK, OK)
    assert git(repo, "push", "origin", "next", check=False).returncode == 0   # only `fresh` is new


def test_pre_push_deleting_a_branch_is_not_blocked(pushable):
    repo, _ = pushable
    git(repo, "checkout", "-q", "-b", "tmp")
    commit(repo, "t", OK, OK)
    git(repo, "push", "-q", "origin", "tmp")
    git(repo, "checkout", "-q", "main")
    assert git(repo, "push", "origin", "--delete", "tmp", check=False).returncode == 0


def test_pre_push_fails_closed_when_the_script_is_missing(pushable):
    repo, _ = pushable
    (repo / "scripts" / "check_commit_identity.py").unlink()
    commit(repo, "n", OK, OK)
    r = git(repo, "push", "origin", "main", check=False)
    assert r.returncode != 0 and "missing" in r.stderr
