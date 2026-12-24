"""Temporary detached git worktree lifecycle for isolated PR reviews."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from core.models import PRInfo, _SerializableModel
from core.scm.base import SCMAdapter

_PR_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._=-]*")
_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")
_REF_FORBIDDEN_CHARS = frozenset("~^:?*[\\")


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
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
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
        or "//" in temp_ref
        or "@{" in temp_ref
        or temp_ref.endswith("/")
        or temp_ref.endswith(".")
        or temp_ref.endswith(".lock")
        or any(
            ch.isspace()
            or ord(ch) < 32
            or ord(ch) == 127
            or ch in _REF_FORBIDDEN_CHARS
            for ch in temp_ref
        )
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


def _resolve_worktrees_base(repo_resolved: Path) -> Path:
    csr_dir = repo_resolved / ".csr"
    if csr_dir.is_symlink():
        raise ValueError(f"Refusing to traverse symlinked .csr directory: {csr_dir}")
    worktrees_base = csr_dir / "worktrees"
    if worktrees_base.is_symlink():
        raise ValueError(
            f"Refusing to traverse symlinked .csr/worktrees directory: {worktrees_base}"
        )
    resolved = worktrees_base.resolve()
    if resolved != worktrees_base or not resolved.is_relative_to(repo_resolved):
        raise ValueError(
            f"Resolved .csr/worktrees path escapes repository root: {worktrees_base}"
        )
    return worktrees_base


def _validate_worktree_path(
    wt_path: Path,
    repo_resolved: Path,
    worktrees_base: Path,
) -> Path:
    if wt_path.is_symlink():
        raise ValueError(f"Refusing to operate on symlinked worktree path: {wt_path}")
    wt_resolved = wt_path.resolve()
    if (
        wt_resolved == repo_resolved
        or repo_resolved.is_relative_to(wt_resolved)
        or not wt_resolved.is_relative_to(worktrees_base)
        or wt_resolved == worktrees_base
    ):
        raise ValueError(
            f"Refusing to clean up path outside .csr/worktrees: {wt_path}"
        )
    cur = Path(os.path.abspath(wt_path))
    while True:
        if cur.is_symlink():
            raise ValueError(
                f"Refusing to traverse symlink inside .csr/worktrees: {cur}"
            )
        if cur.resolve() == worktrees_base:
            break
        parent = cur.parent
        if parent == cur:
            raise ValueError(
                f"Refusing to clean up path outside .csr/worktrees: {wt_path}"
            )
        cur = parent
    return wt_resolved


def _delete_temp_ref_if_present(repo_root: str, temp_ref: str) -> None:
    validated = _validate_temp_ref(temp_ref)
    ref_check = _run_git(
        repo_root,
        ["show-ref", "--verify", "--quiet", validated],
        check=False,
    )
    if ref_check.returncode == 0:
        _run_git(repo_root, ["update-ref", "-d", validated], check=True)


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
    abs_repo_root = os.path.abspath(repo_root)
    repo_resolved = root_path.resolve()
    pr_key = (
        str(pr_info.number)
        if isinstance(pr_info.number, int)
        and not isinstance(pr_info.number, bool)
        and pr_info.number > 0
        else pr_info.id
    )
    pr_id = _validate_pr_id(pr_key)
    repo_name = repo_resolved.name

    head_proc = _run_git(abs_repo_root, ["rev-parse", "HEAD"], check=False)
    local_head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

    status_proc = _run_git(
        abs_repo_root,
        ["status", "--porcelain", "--untracked-files=no"],
        check=True,
    )
    tracked_clean = status_proc.stdout.strip() == ""

    if local_head and local_head.lower() == pr_info.head_sha.lower() and tracked_clean:
        return ReviewCheckout(
            repo_root=abs_repo_root,
            checkout_path=abs_repo_root,
            head_sha=local_head,
            is_temporary=False,
            temp_ref=None,
            graph_project_name=repo_name,
            keep_worktree=keep_worktree,
        )

    worktrees_base = _resolve_worktrees_base(repo_resolved)
    temp_ref = f"refs/csr/pr-{pr_id}"
    raw_fetched_sha = adapter.fetch_pr_head(pr_id, abs_repo_root)

    wt_dir_to_clean: Path | None = None
    try:
        fetched_sha = _validate_sha(raw_fetched_sha, "fetched_sha")
        worktrees_base = _resolve_worktrees_base(repo_resolved)
        worktrees_base.mkdir(parents=True, exist_ok=True)
        wt_dir = worktrees_base / f"pr-{pr_id}-{fetched_sha[:8]}"
        wt_resolved = _validate_worktree_path(wt_dir, repo_resolved, worktrees_base)

        _run_git(abs_repo_root, ["worktree", "unlock", str(wt_resolved)], check=False)
        if wt_resolved.exists():
            _run_git(
                abs_repo_root,
                ["worktree", "remove", "--force", "--force", str(wt_resolved)],
                check=False,
            )
            _remove_path_if_present(wt_resolved)
        _run_git(abs_repo_root, ["worktree", "prune"], check=True)

        wt_dir_to_clean = wt_resolved
        _run_git(
            abs_repo_root,
            ["worktree", "add", "--detach", str(wt_resolved), fetched_sha],
            check=True,
        )
    except Exception:
        if wt_dir_to_clean is not None and not wt_dir_to_clean.is_symlink():
            try:
                _run_git(
                    abs_repo_root,
                    ["worktree", "unlock", str(wt_dir_to_clean)],
                    check=False,
                )
                _run_git(
                    abs_repo_root,
                    ["worktree", "remove", "--force", "--force", str(wt_dir_to_clean)],
                    check=False,
                )
                _remove_path_if_present(wt_dir_to_clean)
                _run_git(abs_repo_root, ["worktree", "prune"], check=False)
            except Exception:
                pass
        try:
            _delete_temp_ref_if_present(abs_repo_root, temp_ref)
        except Exception:
            pass
        raise

    return ReviewCheckout(
        repo_root=abs_repo_root,
        checkout_path=str(wt_resolved),
        head_sha=fetched_sha,
        is_temporary=True,
        temp_ref=temp_ref,
        graph_project_name=f"{repo_name}-csr-pr-{pr_id}",
        keep_worktree=keep_worktree,
    )


def cleanup_checkout(checkout: ReviewCheckout) -> None:
    """Remove a temporary review worktree and its ``refs/csr/pr-<id>`` ref."""
    if not checkout.is_temporary or checkout.keep_worktree:
        return

    if not isinstance(checkout.checkout_path, str) or not checkout.checkout_path.strip():
        raise ValueError(f"Invalid checkout_path: {checkout.checkout_path!r}")

    root_path = _validate_repo_root(checkout.repo_root)
    repo_resolved = root_path.resolve()
    worktrees_base = _resolve_worktrees_base(repo_resolved)
    wt_resolved = _validate_worktree_path(
        Path(checkout.checkout_path), repo_resolved, worktrees_base
    )

    _run_git(
        checkout.repo_root,
        ["worktree", "unlock", str(wt_resolved)],
        check=False,
    )
    _run_git(
        checkout.repo_root,
        ["worktree", "remove", "--force", "--force", str(wt_resolved)],
        check=False,
    )
    _remove_path_if_present(wt_resolved)
    _run_git(checkout.repo_root, ["worktree", "prune"], check=True)

    if checkout.temp_ref:
        _delete_temp_ref_if_present(checkout.repo_root, checkout.temp_ref)
