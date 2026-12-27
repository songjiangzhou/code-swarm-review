"""Controlled Git subprocess boundary and commit SHA validators (L1 infrastructure)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence

_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")
GitCommandResult = subprocess.CompletedProcess[str]


def validate_sha(sha: str, label: str = "sha") -> str:
    """Validate a git commit SHA token before passing it to filesystem or git commands."""
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise ValueError(f"Invalid {label}: {sha!r}")
    return sha


def validate_base_sha(base_sha: str) -> str:
    """Validate a git commit reference/SHA used for base-branch reads."""
    if (
        not isinstance(base_sha, str)
        or not base_sha
        or any(ch.isspace() or ord(ch) < 32 for ch in base_sha)
        or base_sha.startswith("-")
        or ":" in base_sha
    ):
        raise ValueError(f"Invalid base_sha: {base_sha!r}")
    return base_sha


def run_git(
    repo_root: str,
    args: Sequence[str],
    *,
    check: bool = False,
    errors: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command safely without shell interpolation."""
    if errors is not None:
        proc = subprocess.run(
            ["git", "-C", repo_root, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors=errors,
        )
    else:
        proc = subprocess.run(
            ["git", "-C", repo_root, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode})"
            + (f": {detail}" if detail else "")
        )
    return proc


def commit_exists_locally(repo_root: str, sha: str) -> bool:
    """Return True if ``sha`` resolves to a local commit object in ``repo_root``."""
    if not sha or sha.startswith("-") or any(ch.isspace() for ch in sha) or ":" in sha:
        return False
    proc = run_git(repo_root, ["cat-file", "-e", f"{sha}^{{commit}}"], errors="replace")
    return proc.returncode == 0


def resolve_default_branch_sha(repo_root: str) -> str | None:
    """Resolve the default branch commit SHA (origin/HEAD, main, or master) if present."""
    candidates: list[str] = []
    sym = run_git(
        repo_root,
        ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        errors="replace",
    )
    if sym.returncode == 0 and sym.stdout.strip():
        candidates.append(sym.stdout.strip())
    candidates.extend(["origin/main", "main", "origin/master", "master"])

    seen: set[str] = set()
    for ref in candidates:
        if ref in seen:
            continue
        seen.add(ref)
        proc = run_git(
            repo_root,
            ["rev-parse", "--verify", f"{ref}^{{commit}}"],
            errors="replace",
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return None


def read_commit_file_history(
    repo_root: str,
    ref: str | None = None,
    *,
    max_commits: int = 200,
    max_files_per_commit: int = 50,
) -> list[list[str]]:
    """Collect deduplicated changed-file lists per non-merge commit reachable from ``ref``."""
    if isinstance(max_commits, bool) or max_commits < 1:
        raise ValueError(f"Invalid max_commits: {max_commits!r}")
    if isinstance(max_files_per_commit, bool) or max_files_per_commit < 2:
        raise ValueError(f"Invalid max_files_per_commit: {max_files_per_commit!r}")
    target_ref = validate_base_sha(ref) if ref is not None else "HEAD"

    proc = run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "log",
            "--no-merges",
            "--name-only",
            "--pretty=format:%x1e",
            "-n",
            str(max_commits),
            f"{target_ref}^{{commit}}",
            "--",
        ],
        errors="replace",
    )
    if proc.returncode != 0:
        return []

    history: list[list[str]] = []
    for raw_record in proc.stdout.split("\x1e"):
        seen: set[str] = set()
        files: list[str] = []
        for raw_line in raw_record.splitlines():
            path = raw_line.strip()
            if not path or path in seen:
                continue
            seen.add(path)
            files.append(path)
        if 2 <= len(files) <= max_files_per_commit:
            history.append(files)
    return history
