"""Controlled Git subprocess boundary and commit SHA validators (L1 infrastructure)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence

_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")
_EQUAL_DIFF_PATHS_RE = re.compile(r"^a/(.+) b/\1$")
_C_ESCAPES: dict[str, bytes] = {
    "\\": b"\\",
    '"': b'"',
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
}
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
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a git command safely without shell interpolation."""
    if errors is not None:
        proc = subprocess.run(
            ["git", "-C", repo_root, *args],
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors=errors,
        )
    else:
        proc = subprocess.run(
            ["git", "-C", repo_root, *args],
            input=input_text,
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


def _unquote_git_path(raw: str) -> str:
    """Decode a git C-quoted path if wrapped in double quotes."""
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in _C_ESCAPES:
                out.extend(_C_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                out.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _strip_diff_prefix(path: str, prefix: str) -> str:
    return path[len(prefix) :] if path.startswith(prefix) else path


def _parse_diff_git_header_paths(header_line: str) -> tuple[str | None, str | None]:
    rest = header_line[len("diff --git ") :].rstrip("\r\n")
    match = _EQUAL_DIFF_PATHS_RE.match(rest)
    if match:
        same = match.group(1)
        return same, same
    if rest.startswith('"'):
        j = 1
        while j < len(rest):
            if rest[j] == "\\" and j + 1 < len(rest):
                j += 2
                continue
            if rest[j] == '"':
                j += 1
                break
            j += 1
        old_tok = _unquote_git_path(rest[:j])
        new_tok = _unquote_git_path(rest[j:].lstrip(" "))
        return _strip_diff_prefix(old_tok, "a/") or None, _strip_diff_prefix(new_tok, "b/") or None
    if rest.startswith("a/"):
        sep = rest.find(" b/", 2)
        if sep != -1:
            return rest[2:sep] or None, rest[sep + 3 :] or None
    parts = rest.split(" ", 1)
    if len(parts) == 2:
        old_tok = _unquote_git_path(parts[0])
        new_tok = _unquote_git_path(parts[1].lstrip(" "))
        return _strip_diff_prefix(old_tok, "a/") or None, _strip_diff_prefix(new_tok, "b/") or None
    return None, None


def _extract_block_paths(block_lines: list[str]) -> tuple[str | None, str | None]:
    old_path: str | None = None
    new_path: str | None = None
    for raw_line in block_lines[1:]:
        line = raw_line.rstrip("\r\n")
        if line.startswith("@@ "):
            break
        if line.startswith("rename from ") or line.startswith("copy from "):
            old_path = _unquote_git_path(line.split(" ", 2)[2])
        elif line.startswith("rename to ") or line.startswith("copy to "):
            new_path = _unquote_git_path(line.split(" ", 2)[2])
        elif line.startswith("--- "):
            raw_path = _unquote_git_path(line[4:].split("\t", 1)[0])
            if raw_path != "/dev/null" and old_path is None:
                old_path = _strip_diff_prefix(raw_path, "a/")
        elif line.startswith("+++ "):
            raw_path = _unquote_git_path(line[4:].split("\t", 1)[0])
            if raw_path != "/dev/null" and new_path is None:
                new_path = _strip_diff_prefix(raw_path, "b/")
    if old_path is None and new_path is None and block_lines:
        return _parse_diff_git_header_paths(block_lines[0])
    hdr_old, hdr_new = _parse_diff_git_header_paths(block_lines[0]) if block_lines else (None, None)
    return old_path or hdr_old, new_path or hdr_new


def _filter_diff_by_paths(diff_text: str, active_paths: set[str]) -> str:
    if not diff_text or not active_paths:
        return ""
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current is not None:
                blocks.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        blocks.append(current)

    kept: list[str] = []
    for block in blocks:
        old_p, new_p = _extract_block_paths(block)
        if (old_p is not None and old_p in active_paths) or (
            new_p is not None and new_p in active_paths
        ):
            kept.append("".join(block))
    return "".join(kept)


def compute_same_base_tree_diff(
    repo_root: str,
    pr_base_sha: str,
    old_head_sha: str,
    new_head_sha: str,
) -> tuple[str | None, str | None]:
    """Compute a two-tree diff when ``old_head_sha`` and ``new_head_sha`` share a merge-base.

    Returns ``(diff_text, None)`` when both heads share the same unique merge-base with
    ``pr_base_sha`` (even across ``amend``/``fixup``/``rebase -i`` or ``reset``), restricted
    to paths still changed relative to that merge-base, or ``(None, reason)`` when a safe
    same-base diff cannot be computed.
    """
    base_sha = validate_sha(pr_base_sha, "pr_base_sha")
    old_sha = validate_sha(old_head_sha, "old_head_sha")
    new_sha = validate_sha(new_head_sha, "new_head_sha")

    for label, sha in (
        ("pr_base_sha", base_sha),
        ("old_head_sha", old_sha),
        ("new_head_sha", new_sha),
    ):
        if not commit_exists_locally(repo_root, sha):
            return None, f"missing local commit {label} ({sha[:8]})"

    old_mb_proc = run_git(repo_root, ["merge-base", "--all", base_sha, old_sha], errors="replace")
    new_mb_proc = run_git(repo_root, ["merge-base", "--all", base_sha, new_sha], errors="replace")
    old_mbs = sorted({line.strip() for line in old_mb_proc.stdout.splitlines() if line.strip()})
    new_mbs = sorted({line.strip() for line in new_mb_proc.stdout.splitlines() if line.strip()})
    if old_mb_proc.returncode != 0 or new_mb_proc.returncode != 0 or not old_mbs or not new_mbs:
        return None, "merge-base unavailable (shallow clone or unrelated history)"

    if len(old_mbs) != 1 or len(new_mbs) != 1:
        return None, f"multiple merge-bases detected (old={len(old_mbs)}, new={len(new_mbs)})"

    merge_base = old_mbs[0]
    if merge_base != new_mbs[0]:
        return None, f"merge-base changed ({merge_base[:8]} -> {new_mbs[0][:8]})"

    changed_proc = run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            merge_base,
            new_sha,
            "--",
        ],
        errors="replace",
    )
    if changed_proc.returncode != 0:
        return None, f"git diff --name-only failed ({changed_proc.returncode})"

    active_paths = {p for p in changed_proc.stdout.split("\0") if p}
    if not active_paths:
        return "", None

    diff_proc = run_git(
        repo_root,
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--submodule=short",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            old_sha,
            new_sha,
            "--",
        ],
        errors="replace",
    )
    if diff_proc.returncode != 0:
        return None, f"git diff failed ({diff_proc.returncode})"
    return _filter_diff_by_paths(diff_proc.stdout, active_paths), None
