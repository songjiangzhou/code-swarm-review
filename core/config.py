"""Base-branch-safe configuration loader for code-swarm-review."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from core.models import _SerializableModel

DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.lock",
    "*.generated.*",
    "*.pb.go",
    "vendor/**",
    "node_modules/**",
    "dist/**",
    "build/**",
)


@dataclass
class SCMConfig(_SerializableModel):
    provider: str = "github"
    plugin_module: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutoApproveConfig(_SerializableModel):
    enabled: bool = True
    max_risk: str = "CRITICAL"
    exclude_paths: list[str] = field(default_factory=list)


@dataclass
class MemoryConfig(_SerializableModel):
    dismiss_threshold: int = 3
    ignore_threshold: int = 5


@dataclass
class CSRConfig(_SerializableModel):
    scm: SCMConfig = field(default_factory=SCMConfig)
    auto_approve: AutoApproveConfig = field(default_factory=AutoApproveConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS))
    strictness: int = 2
    pass2_model: str | None = None
    max_concurrency: int = 4


def _normalize_rel_path(rel_path: str) -> str:
    posix = PurePosixPath(rel_path.lstrip("/"))
    if not posix.parts or posix.as_posix() == "." or ".." in posix.parts:
        raise ValueError(f"Invalid relative path: {rel_path}")
    return posix.as_posix()


def _validate_base_sha(base_sha: str) -> str:
    if (
        not isinstance(base_sha, str)
        or not base_sha
        or any(ch.isspace() for ch in base_sha)
        or base_sha.startswith("-")
        or ":" in base_sha
    ):
        raise ValueError(f"Invalid base_sha: {base_sha!r}")
    return base_sha


def _run_git(repo_root: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def read_base_file(repo_root: str, base_sha: str | None, rel_path: str) -> str | None:
    """Read a repo-relative file from ``base_sha`` via ``git show``, or disk when ``base_sha`` is None.

    When ``base_sha`` is provided, validates ``base_sha`` and verifies the commit
    object before reading; never falls back to the working-tree file so PR
    changes cannot tamper with review configuration, rules, or noise memory.
    """
    norm_path = _normalize_rel_path(rel_path)
    if base_sha is not None:
        sha = _validate_base_sha(base_sha)
        commit_check = _run_git(repo_root, ["cat-file", "-e", f"{sha}^{{commit}}"])
        if commit_check.returncode != 0:
            raise RuntimeError(
                f"Invalid or unavailable base commit {sha!r} in {repo_root}: {commit_check.stderr.strip()}"
            )

        tree_check = _run_git(repo_root, ["ls-tree", sha, "--", norm_path])
        if tree_check.returncode != 0:
            raise RuntimeError(
                f"Failed to inspect tree for {sha}:{norm_path}: {tree_check.stderr.strip()}"
            )
        if not tree_check.stdout.strip():
            return None
        parts = tree_check.stdout.split(None, 2)
        if len(parts) < 2 or parts[1] != "blob":
            return None

        proc = _run_git(repo_root, ["show", f"{sha}:{norm_path}"])
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to read {sha}:{norm_path} via git show: {proc.stderr.strip()}"
            )
        return proc.stdout

    target = Path(repo_root) / norm_path
    if not target.is_file():
        return None
    return target.read_text(encoding="utf-8")


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Expected object for '{name}' in .csr/config.json")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Expected boolean for '{name}' in .csr/config.json")
    return value


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Expected integer for '{name}' in .csr/config.json")
    return value


def load_config(repo_root: str, base_sha: str | None = None) -> CSRConfig:
    """Load ``.csr/config.json`` safely from ``base_sha`` (or disk if ``base_sha`` is None)."""
    raw = read_base_file(repo_root, base_sha, ".csr/config.json")
    if raw is None or not raw.strip():
        return CSRConfig()

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in .csr/config.json: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Expected object for 'root' in .csr/config.json")

    scm_data = _require_dict(data.get("scm"), "scm")
    scm_options = _require_dict(scm_data.get("options"), "scm.options")
    scm = SCMConfig(
        provider=str(scm_data.get("provider", "github")),
        plugin_module=scm_data.get("plugin_module", None),
        options=dict(scm_options),
    )

    aa_data = _require_dict(data.get("auto_approve"), "auto_approve")
    exclude_paths = aa_data.get("exclude_paths", [])
    if exclude_paths is None:
        exclude_paths = []
    if not isinstance(exclude_paths, list):
        raise ValueError("Expected array for 'auto_approve.exclude_paths' in .csr/config.json")
    auto_approve = AutoApproveConfig(
        enabled=_require_bool(aa_data.get("enabled", True), "auto_approve.enabled"),
        max_risk=str(aa_data.get("max_risk", "CRITICAL")),
        exclude_paths=[str(p) for p in exclude_paths],
    )

    mem_data = _require_dict(data.get("memory"), "memory")
    memory = MemoryConfig(
        dismiss_threshold=_require_int(
            mem_data.get("dismiss_threshold", 3), "memory.dismiss_threshold"
        ),
        ignore_threshold=_require_int(
            mem_data.get("ignore_threshold", 5), "memory.ignore_threshold"
        ),
    )

    ignore_patterns = data.get("ignore_patterns")
    if ignore_patterns is None:
        resolved_ignores = list(DEFAULT_IGNORE_PATTERNS)
    else:
        if not isinstance(ignore_patterns, list):
            raise ValueError("Expected array for 'ignore_patterns' in .csr/config.json")
        resolved_ignores = [str(p) for p in ignore_patterns]

    return CSRConfig(
        scm=scm,
        auto_approve=auto_approve,
        memory=memory,
        ignore_patterns=resolved_ignores,
        strictness=_require_int(data.get("strictness", 2), "strictness"),
        pass2_model=data.get("pass2_model", None),
        max_concurrency=_require_int(data.get("max_concurrency", 4), "max_concurrency"),
    )
