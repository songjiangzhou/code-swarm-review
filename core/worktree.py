"""Temporary detached git worktree lifecycle for isolated PR reviews."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from core.models import PRInfo, _SerializableModel
from core.scm.base import SCMAdapter

_PR_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._=-]*")


@dataclass
class ReviewCheckout(_SerializableModel):
    """Resolved local checkout target and cleanup metadata for a PR review."""

    repo_root: str
    checkout_path: str
    head_sha: str
    is_temporary: bool
    temp_ref: str | None
    graph_project_name: str
    keep_worktree: bool = False


def _validate_pr_id(pr_id: str) -> str:
    """Validate canonical PR identifier against path traversal, option injection, and unsafe ref names."""
    if (
        not isinstance(pr_id, str)
        or not pr_id
        or "\n" in pr_id
        or "\r" in pr_id
        or ".." in pr_id
        or pr_id.endswith(".")
        or pr_id.endswith(".lock")
        or not _PR_ID_RE.fullmatch(pr_id)
    ):
        raise ValueError(f"Invalid PR id for worktree/ref naming: {pr_id!r}")
    return pr_id


def _validate_sha(sha: str, label: str = "fetched_sha") -> str:
    """Validate a git commit SHA token before passing it to filesystem or git commands."""
    if (
        not isinstance(sha, str)
        or not sha
        or sha.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in sha)
        or "/" in sha
        or "\\" in sha
        or ".." in sha
        or ":" in sha
    ):
        raise ValueError(f"Invalid {label}: {sha!r}")
    return sha


def _validate_temp_ref(temp_ref: str) -> str:
    """Validate a temporary review ref name under ``refs/csr/``."""
    if (
        not isinstance(temp_ref, str)
        or not temp_ref.startswith("refs/csr/")
        or len(temp_ref) <= len("refs/csr/")
        or temp_ref.startswith("-")
        or ".." in temp_ref
        or temp_ref.endswith("/")
        or temp_ref.endswith(".")
        or temp_ref.endswith(".lock")
        or any(ch.isspace() or ord(ch) < 32 for ch in temp_ref)
    ):
        raise ValueError(f"Invalid temp_ref: {temp_ref!r}")
    return temp_ref


def _validate_repo_root(repo_root: str) -> Path:
    if not isinstance(repo_root, str) or not repo_root:
        raise ValueError(f"Invalid repo_root: {repo_root!r}")
    root_path = Path(repo_root)
    if not root_path.is_dir():
        raise ValueError(f"repo_root does not exist or is not a directory: {repo_root!r}")
    return root_path


def _run_git(
    repo_root: str,
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", repo_root, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode})"
            + (f": {detail}" if detail else "")
        )
    return proc


def _remove_path_if_present(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def prepare_checkout(
    repo_root: str,
    pr_info: PRInfo,
    adapter: SCMAdapter,
    keep_worktree: bool = False,
) -> ReviewCheckout:
    """Prepare a clean local checkout for reviewing ``pr_info``.

    Uses ``repo_root`` directly only when local ``HEAD`` matches ``pr_info.head_sha``
    and tracked files are clean. Otherwise fetches the PR head and creates an
    isolated detached worktree under ``.csr/worktrees/pr-<id>-<short_sha>``.
    """
    root_path = _validate_repo_root(repo_root)
    pr_key = str(pr_info.number) if pr_info.number > 0 else pr_info.id
    pr_id = _validate_pr_id(pr_key)
    repo_name = root_path.resolve().name

    head_proc = _run_git(repo_root, ["rev-parse", "HEAD"], check=False)
    local_head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

    status_proc = _run_git(
        repo_root,
        ["status", "--porcelain", "--untracked-files=no"],
        check=True,
    )
    tracked_clean = status_proc.stdout.strip() == ""

    if local_head and local_head == pr_info.head_sha and tracked_clean:
        return ReviewCheckout(
            repo_root=repo_root,
            checkout_path=repo_root,
            head_sha=local_head,
            is_temporary=False,
            temp_ref=None,
            graph_project_name=repo_name,
            keep_worktree=keep_worktree,
        )

    fetched_sha = _validate_sha(adapter.fetch_pr_head(pr_id, repo_root), "fetched_sha")

    worktrees_base = root_path.resolve() / ".csr" / "worktrees"
    worktrees_base.mkdir(parents=True, exist_ok=True)
    wt_dir = worktrees_base / f"pr-{pr_id}-{fetched_sha[:8]}"
    if not wt_dir.resolve().is_relative_to(worktrees_base.resolve()):
        raise ValueError(f"Resolved worktree path escapes .csr/worktrees: {wt_dir}")

    if wt_dir.exists() or wt_dir.is_symlink():
        _run_git(repo_root, ["worktree", "remove", "--force", str(wt_dir)], check=False)
        _remove_path_if_present(wt_dir)
        _run_git(repo_root, ["worktree", "prune"], check=True)
    else:
        _run_git(repo_root, ["worktree", "prune"], check=True)

    _run_git(
        repo_root,
        ["worktree", "add", "--detach", str(wt_dir), fetched_sha],
        check=True,
    )

    return ReviewCheckout(
        repo_root=repo_root,
        checkout_path=str(wt_dir),
        head_sha=fetched_sha,
        is_temporary=True,
        temp_ref=f"refs/csr/pr-{pr_id}",
        graph_project_name=f"{repo_name}-csr-pr-{pr_id}",
        keep_worktree=keep_worktree,
    )


def cleanup_checkout(checkout: ReviewCheckout) -> None:
    """Remove a temporary review worktree and its ``refs/csr/pr-<id>`` ref."""
    if not checkout.is_temporary or checkout.keep_worktree:
        return

    root_path = _validate_repo_root(checkout.repo_root)
    repo_resolved = root_path.resolve()
    worktrees_base_resolved = (repo_resolved / ".csr" / "worktrees").resolve()
    wt_path = Path(checkout.checkout_path)
    wt_resolved = wt_path.resolve()

    if (
        wt_resolved == repo_resolved
        or repo_resolved.is_relative_to(wt_resolved)
        or not wt_resolved.is_relative_to(worktrees_base_resolved)
        or wt_resolved == worktrees_base_resolved
    ):
        raise ValueError(
            f"Refusing to clean up path outside .csr/worktrees: {checkout.checkout_path!r}"
        )

    _run_git(checkout.repo_root, ["worktree", "remove", "--force", str(wt_resolved)], check=False)
    _remove_path_if_present(wt_resolved)
    _run_git(checkout.repo_root, ["worktree", "prune"], check=True)

    if checkout.temp_ref:
        temp_ref = _validate_temp_ref(checkout.temp_ref)
        ref_check = _run_git(
            checkout.repo_root,
            ["show-ref", "--verify", "--quiet", temp_ref],
            check=False,
        )
        if ref_check.returncode == 0:
            _run_git(checkout.repo_root, ["update-ref", "-d", temp_ref], check=True)
