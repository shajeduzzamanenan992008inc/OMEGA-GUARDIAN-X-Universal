"""Safe local/remote Git synchronization.

This module answers one question without guessing: given a local worktree and a
configured remote branch, is the local branch up to date, ahead, behind, or
diverged?  It then performs only the operation that state allows:

* ``push`` when the local branch is strictly ahead and the remote is unchanged;
* ``pull`` when the remote is strictly ahead and the worktree is clean.

The implementation never force-pushes, never pushes a protected/default branch,
never merges, and never runs a shell.  Every operation verifies the resulting
object id against the expected value before reporting success.  A failed pull
restores the recorded pre-merge commit so a partial update cannot be presented
as a successful sync.

Remote reads use ``git ls-remote``/``git fetch`` only; no remote write happens
without ``confirm=True``.  The module is stdlib-only and usable entirely offline
against a local bare repository or a ``file://`` remote.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .git import git_available, inspect_repository, remote_summary, run_git

PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "release"})
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_TIMEOUT = 180


class SyncError(RuntimeError):
    """A synchronization operation could not be completed safely."""


class SyncRefused(SyncError):
    """The requested operation is not allowed in the current state."""

    def __init__(self, message: str, *, code: str = "sync_refused") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SyncPlan:
    root: str
    remote: str
    branch: str
    local_head: str
    remote_head: str | None
    ahead: int | None
    behind: int | None
    state: str
    clean: bool
    protected: bool
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _resolve_root(root: Path | str) -> Path:
    path = Path(root).expanduser().resolve(strict=True)
    if not path.is_dir():
        raise SyncRefused("Sync target must be a project directory.", code="not_a_directory")
    if not git_available():
        raise SyncRefused("Git executable was not found on PATH.", code="git_unavailable")
    probe = run_git(["rev-parse", "--is-inside-work-tree"], cwd=path)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise SyncRefused(f"Not a Git worktree: {path}", code="not_a_worktree")
    return path


def _validate_remote(remote: str) -> str:
    if not isinstance(remote, str) or not _REMOTE_RE.fullmatch(remote):
        raise SyncRefused(
            "Remote must be a configured remote name (letters, digits, '.', '_' or '-').",
            code="invalid_remote",
        )
    return remote


def _validate_branch(root: Path, branch: str) -> str:
    if not isinstance(branch, str) or not branch or branch.startswith("-"):
        raise SyncRefused("Branch name is invalid.", code="invalid_branch")
    checked = run_git(["check-ref-format", "--branch", branch], cwd=root)
    if checked.returncode != 0:
        raise SyncRefused("Branch name is invalid.", code="invalid_branch")
    return branch


def _current_branch(root: Path) -> str:
    result = run_git(["branch", "--show-current"], cwd=root)
    branch = result.stdout.strip()
    if result.returncode != 0 or not branch:
        raise SyncRefused(
            "The worktree is in detached HEAD state; check out a branch first.",
            code="detached_head",
        )
    return branch


def _local_head(root: Path) -> str:
    result = run_git(["rev-parse", "HEAD"], cwd=root)
    value = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", value):
        raise SyncError("Could not resolve the local HEAD commit.")
    return value


def _worktree_clean(root: Path) -> bool:
    result = run_git(["status", "--porcelain", "--untracked-files=no"], cwd=root)
    if result.returncode != 0:
        raise SyncError("Could not read the worktree status.")
    return not result.stdout.strip()


def _remote_head(root: Path, remote: str, branch: str) -> str | None:
    result = run_git(
        ["ls-remote", "--heads", "--", remote, f"refs/heads/{branch}"],
        cwd=root,
        timeout=60,
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise SyncError(f"Could not read remote branch '{branch}': {message[:300]}")
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == f"refs/heads/{branch}":
            if re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                return parts[0]
    return None


def _fetch(root: Path, remote: str, branch: str) -> str:
    tracking = f"refs/remotes/{remote}/{branch}"
    result = run_git(
        ["fetch", "--quiet", "--no-tags", "--", remote, f"+refs/heads/{branch}:{tracking}"],
        cwd=root,
        timeout=120,
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise SyncError(f"Fetch from '{remote}' failed: {message[:300]}")
    resolved = run_git(["rev-parse", tracking], cwd=root)
    value = resolved.stdout.strip()
    if resolved.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", value):
        raise SyncError("Fetched remote tracking ref could not be resolved.")
    return value


def plan_sync(root: Path | str, *, remote: str = "origin", branch: str | None = None) -> SyncPlan:
    """Return a deterministic, read-only sync plan for one branch.

    ``git fetch`` updates remote-tracking refs and ``FETCH_HEAD`` but never the
    worktree, the index, or the local branch.  No remote write is performed.
    """

    path = _resolve_root(root)
    remote = _validate_remote(remote)
    repo = inspect_repository(path)
    branch = _validate_branch(path, branch or repo["branch"] or _current_branch(path))
    local_head = _local_head(path)
    remote_head = _remote_head(path, remote, branch)
    clean = _worktree_clean(path)
    protected = branch in PROTECTED_BRANCHES
    reasons: list[str] = []

    if remote_head is None:
        return SyncPlan(
            root=str(path),
            remote=remote,
            branch=branch,
            local_head=local_head,
            remote_head=None,
            ahead=None,
            behind=None,
            state="remote_branch_missing",
            clean=clean,
            protected=protected,
            reasons=["The remote branch does not exist yet; an approved first push would create it."],
        )

    fetched = _fetch(path, remote, branch)
    if fetched != remote_head:
        # A concurrent remote update between ls-remote and fetch.  Report the
        # observed head rather than pretending the plan is stable.
        remote_head = fetched

    counts = run_git(
        ["rev-list", "--left-right", "--count", f"HEAD...{remote_head}"],
        cwd=path,
        timeout=60,
    )
    if counts.returncode != 0:
        raise SyncError("Could not compare local and remote history.")
    try:
        ahead_text, behind_text = counts.stdout.split()
        ahead, behind = int(ahead_text), int(behind_text)
    except (ValueError, TypeError) as exc:
        raise SyncError("Unexpected git rev-list output while comparing histories.") from exc

    if ahead == 0 and behind == 0:
        state = "up_to_date"
    elif ahead > 0 and behind == 0:
        state = "ahead"
        reasons.append("The local branch has commits the remote does not.")
    elif ahead == 0 and behind > 0:
        state = "behind"
        reasons.append("The remote branch has commits the local branch does not.")
    else:
        state = "diverged"
        reasons.append(
            "Both branches have unique commits; OGX refuses to merge, rebase or "
            "force-push automatically."
        )
    if protected:
        reasons.append(f"'{branch}' is a protected branch; automated push is refused.")
    if not clean:
        reasons.append("The worktree has tracked changes; pull is refused until it is clean.")

    return SyncPlan(
        root=str(path),
        remote=remote,
        branch=branch,
        local_head=local_head,
        remote_head=remote_head,
        ahead=ahead,
        behind=behind,
        state=state,
        clean=clean,
        protected=protected,
        reasons=reasons,
    )


def push_sync(
    root: Path | str,
    *,
    remote: str = "origin",
    branch: str | None = None,
    confirm: bool = False,
    timeout: int = 120,
) -> dict[str, Any]:
    """Push a strictly-ahead local branch without force.

    Refuses protected branches, divergence, and any plan whose remote head moved
    between planning and execution.  Verifies the remote head afterwards.
    """

    if not confirm:
        raise SyncRefused("Pushing requires explicit confirmation.", code="confirmation_required")
    if not 1 <= timeout <= _MAX_TIMEOUT:
        raise SyncRefused(f"timeout must be between 1 and {_MAX_TIMEOUT} seconds.", code="invalid_timeout")

    path = _resolve_root(root)
    remote = _validate_remote(remote)
    plan = plan_sync(path, remote=remote, branch=branch)
    if plan.protected:
        raise SyncRefused(
            f"OGX refuses to push protected branch '{plan.branch}' automatically.",
            code="protected_branch",
        )
    if plan.state == "up_to_date":
        return {"state": "up_to_date", "pushed": False, "branch": plan.branch,
                "remote": remote, "head": plan.local_head, "plan": plan.to_dict()}
    if plan.state == "remote_branch_missing":
        raise SyncRefused(
            "The remote branch does not exist. Create it explicitly before syncing.",
            code="remote_branch_missing",
        )
    if plan.state != "ahead":
        raise SyncRefused(
            f"Push is refused while the branches are '{plan.state}'.",
            code="not_strictly_ahead",
        )

    before_remote = plan.remote_head
    result = run_git(
        ["push", "--", remote, f"refs/heads/{plan.branch}:refs/heads/{plan.branch}"],
        cwd=path,
        timeout=timeout,
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise SyncError(f"Push failed without retry: {message[:400]}")

    observed = _remote_head(path, remote, plan.branch)
    if observed != plan.local_head:
        raise SyncError(
            "Push reported success but the remote head does not match the local head; "
            "the remote may have been updated concurrently."
        )
    return {
        "state": "pushed",
        "pushed": True,
        "branch": plan.branch,
        "remote": remote,
        "previous_remote_head": before_remote,
        "head": observed,
        "integrity": "verified",
        "plan": plan.to_dict(),
    }


def pull_sync(
    root: Path | str,
    *,
    remote: str = "origin",
    branch: str | None = None,
    confirm: bool = False,
    timeout: int = 120,
) -> dict[str, Any]:
    """Fast-forward the local branch to a strictly-ahead remote branch.

    Refuses a dirty worktree, divergence, and a branch that is ahead.  On any
    post-merge verification failure the recorded pre-merge commit is restored.
    """

    if not confirm:
        raise SyncRefused("Pulling requires explicit confirmation.", code="confirmation_required")
    if not 1 <= timeout <= _MAX_TIMEOUT:
        raise SyncRefused(f"timeout must be between 1 and {_MAX_TIMEOUT} seconds.", code="invalid_timeout")

    path = _resolve_root(root)
    remote = _validate_remote(remote)
    plan = plan_sync(path, remote=remote, branch=branch)
    if plan.state == "up_to_date":
        return {"state": "up_to_date", "pulled": False, "branch": plan.branch,
                "remote": remote, "head": plan.local_head, "plan": plan.to_dict()}
    if not plan.clean:
        raise SyncRefused(
            "The worktree has tracked changes; commit or stash them before pulling.",
            code="dirty_worktree",
        )
    if plan.state != "behind":
        raise SyncRefused(
            f"Pull is refused while the branches are '{plan.state}'.",
            code="not_strictly_behind",
        )
    if plan.remote_head is None:
        raise SyncRefused("The remote branch disappeared during planning.", code="remote_branch_missing")

    pre_head = plan.local_head
    tracking = f"refs/remotes/{remote}/{plan.branch}"
    merged = run_git(["merge", "--ff-only", tracking], cwd=path, timeout=timeout)
    if merged.returncode != 0:
        message = (merged.stderr or merged.stdout).strip()
        raise SyncError(f"Fast-forward pull failed: {message[:400]}")

    observed = _local_head(path)
    if observed != plan.remote_head:
        restored = run_git(["reset", "--hard", pre_head], cwd=path, timeout=60)
        if restored.returncode != 0:
            raise SyncError(
                "Pull produced an unexpected head and rollback failed; inspect the "
                "worktree before continuing."
            )
        raise SyncError(
            "Pull produced an unexpected head; the previous commit was restored."
        )
    return {
        "state": "pulled",
        "pulled": True,
        "branch": plan.branch,
        "remote": remote,
        "previous_head": pre_head,
        "head": observed,
        "integrity": "verified",
        "plan": plan.to_dict(),
    }


def describe_remote(root: Path | str, remote: str = "origin") -> dict[str, Any]:
    """Return the sanitized remote identity without exposing credentials."""

    path = _resolve_root(root)
    remote = _validate_remote(remote)
    result = run_git(["remote", "get-url", remote], cwd=path)
    if result.returncode != 0:
        raise SyncRefused(f"Remote '{remote}' is not configured.", code="unknown_remote")
    return {"remote": remote, **remote_summary(result.stdout.strip())}


__all__ = [
    "PROTECTED_BRANCHES",
    "SyncError",
    "SyncPlan",
    "SyncRefused",
    "describe_remote",
    "plan_sync",
    "pull_sync",
    "push_sync",
]
