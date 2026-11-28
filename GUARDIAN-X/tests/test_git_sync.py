"""Offline end-to-end tests for safe local/remote Git synchronization.

Every test runs against a throwaway bare repository and two working clones, so
no network, credential, or GitHub account is involved.  These exercise the same
``git`` operations a real remote would receive.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ogx.connectors.sync import (
    SyncError,
    SyncRefused,
    describe_remote,
    plan_sync,
    pull_sync,
    push_sync,
)

pytestmark = pytest.mark.skipif(
    subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
    reason="git is not installed",
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr or result.stdout}")
    return result.stdout.strip()


def _configure(cwd: Path) -> None:
    _git(cwd, "config", "user.email", "sync-test@example.invalid")
    _git(cwd, "config", "user.name", "Sync Test")
    _git(cwd, "config", "commit.gpgsign", "false")
    _git(cwd, "config", "init.defaultBranch", "main")


def _commit(cwd: Path, name: str, content: str) -> str:
    (cwd / name).write_text(content, encoding="utf-8")
    _git(cwd, "add", name)
    _git(cwd, "commit", "-m", f"update {name}")
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture()
def workspace(tmp_path: Path) -> dict[str, Path]:
    remote = tmp_path / "origin.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=main")
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "--initial-branch=main")
    _configure(seed)
    _commit(seed, "README.md", "hello\n")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-u", "origin", "main")

    local = tmp_path / "local"
    _git(tmp_path, "clone", str(remote), str(local))
    _configure(local)
    _git(local, "checkout", "-b", "feature/sync")
    _commit(local, "local.txt", "local\n")
    _git(local, "push", "-u", "origin", "feature/sync")

    other = tmp_path / "other"
    _git(tmp_path, "clone", str(remote), str(other))
    _configure(other)
    _git(other, "checkout", "-b", "feature/sync", "origin/feature/sync")

    return {"remote": remote, "seed": seed, "local": local, "other": other}


def test_plan_reports_up_to_date(workspace):
    plan = plan_sync(workspace["local"], branch="feature/sync")
    assert plan.state == "up_to_date"
    assert plan.ahead == 0 and plan.behind == 0
    assert plan.local_head == plan.remote_head
    assert plan.clean is True
    assert plan.protected is False


def test_plan_reports_ahead_after_a_local_commit(workspace):
    _commit(workspace["local"], "ahead.txt", "ahead\n")
    plan = plan_sync(workspace["local"], branch="feature/sync")
    assert plan.state == "ahead"
    assert plan.ahead == 1 and plan.behind == 0


def test_plan_reports_behind_after_a_remote_commit(workspace):
    _commit(workspace["other"], "remote.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    plan = plan_sync(workspace["local"], branch="feature/sync")
    assert plan.state == "behind"
    assert plan.ahead == 0 and plan.behind == 1


def test_plan_reports_divergence(workspace):
    _commit(workspace["local"], "local-side.txt", "local\n")
    _commit(workspace["other"], "remote-side.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    plan = plan_sync(workspace["local"], branch="feature/sync")
    assert plan.state == "diverged"
    assert plan.ahead == 1 and plan.behind == 1


def test_push_requires_confirmation(workspace):
    _commit(workspace["local"], "ahead.txt", "ahead\n")
    with pytest.raises(SyncRefused) as excinfo:
        push_sync(workspace["local"], branch="feature/sync")
    assert excinfo.value.code == "confirmation_required"


def test_approved_push_updates_the_remote_and_verifies_integrity(workspace):
    expected = _commit(workspace["local"], "ahead.txt", "ahead\n")
    result = push_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert result["state"] == "pushed"
    assert result["head"] == expected
    assert result["integrity"] == "verified"
    remote_head = _git(workspace["remote"], "rev-parse", "refs/heads/feature/sync")
    assert remote_head == expected
    assert plan_sync(workspace["local"], branch="feature/sync").state == "up_to_date"


def test_up_to_date_push_is_a_no_op(workspace):
    result = push_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert result["state"] == "up_to_date"
    assert result["pushed"] is False


def test_push_refuses_a_diverged_branch(workspace):
    _commit(workspace["local"], "local-side.txt", "local\n")
    _commit(workspace["other"], "remote-side.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    with pytest.raises(SyncRefused) as excinfo:
        push_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert excinfo.value.code == "not_strictly_ahead"


def test_push_refuses_protected_branches(workspace):
    with pytest.raises(SyncRefused) as excinfo:
        push_sync(workspace["local"], branch="main", confirm=True)
    assert excinfo.value.code == "protected_branch"


def test_pull_fast_forwards_the_local_branch(workspace):
    _commit(workspace["other"], "remote.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    expected = _git(workspace["other"], "rev-parse", "HEAD")
    result = pull_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert result["state"] == "pulled"
    assert result["head"] == expected
    assert _git(workspace["local"], "rev-parse", "HEAD") == expected


def test_pull_refuses_a_diverged_branch(workspace):
    _commit(workspace["local"], "local-side.txt", "local\n")
    _commit(workspace["other"], "remote-side.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    with pytest.raises(SyncRefused) as excinfo:
        pull_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert excinfo.value.code == "not_strictly_behind"


def test_pull_refuses_a_dirty_worktree(workspace):
    _commit(workspace["other"], "remote.txt", "remote\n")
    _git(workspace["other"], "push", "origin", "feature/sync")
    (workspace["local"] / "local.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(SyncRefused) as excinfo:
        pull_sync(workspace["local"], branch="feature/sync", confirm=True)
    assert excinfo.value.code == "dirty_worktree"


def test_remote_branch_missing_is_reported_without_writing(workspace):
    plan = plan_sync(workspace["local"], branch="feature/not-created")
    assert plan.state == "remote_branch_missing"
    assert plan.remote_head is None
    with pytest.raises(SyncRefused) as excinfo:
        push_sync(workspace["local"], branch="feature/not-created", confirm=True)
    assert excinfo.value.code == "remote_branch_missing"


def test_invalid_remote_names_are_refused(workspace):
    for name in ("", "-f", "origin --upload-pack=evil", "../origin"):
        with pytest.raises(SyncRefused):
            plan_sync(workspace["local"], remote=name)


def test_describe_remote_strips_credentials(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _configure(repo)
    _git(repo, "remote", "add", "origin", "https://user:secret@example.invalid/org/repo.git")
    described = describe_remote(repo)
    assert described["remote"] == "origin"
    assert "secret" not in described["url"]
    assert described["provider"] == "generic-git"


def test_unknown_remote_is_refused(workspace):
    with pytest.raises(SyncRefused) as excinfo:
        describe_remote(workspace["local"], "upstream")
    assert excinfo.value.code == "unknown_remote"


def test_sync_error_is_a_runtime_error():
    assert issubclass(SyncError, RuntimeError)


def test_cli_sync_plan_and_guarded_push(workspace, capsys, monkeypatch):
    from ogx.cli import main

    # Exercise the CLI's local break-glass path so the requested push actually
    # runs instead of queueing an email approval.
    monkeypatch.setenv("OGX_ALLOW_UNAPPROVED_WRITES", "1")
    local = str(workspace["local"])
    assert main(["repo", "sync-plan", local, "--branch", "feature/sync"]) == 0
    output = capsys.readouterr().out
    assert '"up_to_date"' in output

    _commit(workspace["local"], "cli-ahead.txt", "ahead\n")
    assert main(["repo", "sync-push", local, "--branch", "feature/sync"]) == 2
    assert plan_sync(local, branch="feature/sync").state == "ahead"
    assert main(["repo", "sync-push", local, "--branch", "feature/sync", "--confirm"]) == 0
    assert plan_sync(local, branch="feature/sync").state == "up_to_date"
