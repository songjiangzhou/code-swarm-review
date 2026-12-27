"""Base-branch-safe configuration loader for code-swarm-review."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any

from core.config_schema import (
    DEFAULT_CONSTITUTION_FILES,
    DEFAULT_CONSTITUTION_MAX_CHARS,
    DEFAULT_IGNORE_PATTERNS,
    VALID_RISK_LEVELS,
    AutoApproveConfig,
    CSRConfig,
    MemoryConfig,
    SCMConfig,
    SlicerConfig,
)
from core.git_ops import run_git, validate_base_sha
from core.memory_store import split_rules_md
from core.models import RiskLevel, Strictness

__all__ = [
    "DEFAULT_CONSTITUTION_FILES",
    "DEFAULT_CONSTITUTION_MAX_CHARS",
    "DEFAULT_IGNORE_PATTERNS",
    "VALID_RISK_LEVELS",
    "AutoApproveConfig",
    "CSRConfig",
    "MemoryConfig",
    "SCMConfig",
    "SlicerConfig",
    "load_base_constitution",
    "load_config",
    "read_base_file",
]

_GIT_REGULAR_FILE_MODES: frozenset[str] = frozenset({"100644", "100755"})


def _normalize_rel_path(rel_path: str) -> str:
    if (
        not isinstance(rel_path, str)
        or not rel_path
        or rel_path.startswith("/")
        or any(ord(ch) < 32 for ch in rel_path)
    ):
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    posix = PurePosixPath(rel_path)
    if not posix.parts or posix.as_posix() == "." or ".." in posix.parts:
        raise ValueError(f"Invalid relative path: {rel_path!r}")
    return posix.as_posix()


def read_base_file(repo_root: str, base_sha: str | None, rel_path: str) -> str | None:
    """Read a repo-relative file from ``base_sha`` via git objects, or disk when ``base_sha`` is None.

    When ``base_sha`` is provided, validates ``base_sha`` and verifies the commit
    object before reading; never falls back to the working-tree file so PR
    changes cannot tamper with review configuration, rules, or noise memory.
    Only regular file blobs (modes 100644/100755) are read from git trees, and
    disk reads reject symlinks escaping ``repo_root``.
    """
    norm_path = _normalize_rel_path(rel_path)
    if base_sha is not None:
        sha = validate_base_sha(base_sha)
        commit_check = run_git(repo_root, ["cat-file", "-e", f"{sha}^{{commit}}"])
        if commit_check.returncode != 0:
            raise RuntimeError(
                f"Invalid or unavailable base commit {sha!r} in {repo_root}: {commit_check.stderr.strip()}"
            )

        tree_check = run_git(
            repo_root, ["--literal-pathspecs", "ls-tree", "-z", sha, "--", norm_path]
        )
        if tree_check.returncode != 0:
            raise RuntimeError(
                f"Failed to inspect tree for {sha}:{norm_path}: {tree_check.stderr.strip()}"
            )
        if not tree_check.stdout:
            return None

        matched_oid: str | None = None
        for entry in tree_check.stdout.split("\0"):
            if not entry:
                continue
            meta, sep, entry_path = entry.partition("\t")
            if not sep or entry_path != norm_path:
                continue
            parts = meta.split()
            if (
                len(parts) == 3
                and parts[0] in _GIT_REGULAR_FILE_MODES
                and parts[1] == "blob"
            ):
                matched_oid = parts[2]
            break

        if matched_oid is None:
            return None

        proc = run_git(repo_root, ["cat-file", "blob", matched_oid])
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to read {sha}:{norm_path} via git cat-file: {proc.stderr.strip()}"
            )
        return proc.stdout

    root_resolved = Path(repo_root).resolve()
    target = Path(repo_root) / norm_path
    target_resolved = target.resolve()
    if not target_resolved.is_relative_to(root_resolved):
        raise ValueError(f"Path escapes repository root: {rel_path!r}")
    if not target_resolved.is_file():
        return None
    return target_resolved.read_text(encoding="utf-8")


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


def _require_positive_int(value: Any, name: str) -> int:
    parsed = _require_int(value, name)
    if parsed < 1:
        raise ValueError(f"Expected positive integer (>= 1) for '{name}' in .csr/config.json")
    return parsed


def _require_non_negative_int(value: Any, name: str) -> int:
    parsed = _require_int(value, name)
    if parsed < 0:
        raise ValueError(f"Expected non-negative integer (>= 0) for '{name}' in .csr/config.json")
    return parsed


def _require_str(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Expected string for '{name}' in .csr/config.json")
    if not allow_empty and not value.strip():
        raise ValueError(f"Expected non-empty string for '{name}' in .csr/config.json")
    return value


def _require_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Expected string or null for '{name}' in .csr/config.json")
    return value


def _require_str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"Expected array for '{name}' in .csr/config.json")
    result: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str):
            raise ValueError(
                f"Expected string for '{name}[{idx}]' in .csr/config.json"
            )
        result.append(item)
    return result


def _require_strictness(value: Any, name: str = "strictness") -> Strictness:
    parsed = _require_positive_int(value, name)
    if parsed == 1:
        return 1
    if parsed == 2:
        return 2
    if parsed == 3:
        return 3
    raise ValueError(f"Expected '{name}' in .csr/config.json to be 1, 2, or 3, got {value!r}")


def _require_risk_level(value: Any, name: str = "auto_approve.max_risk") -> RiskLevel:
    raw = _require_str(value, name).strip().upper()
    if raw == "LOW":
        return "LOW"
    if raw == "MEDIUM":
        return "MEDIUM"
    if raw == "HIGH":
        return "HIGH"
    if raw == "CRITICAL":
        return "CRITICAL"
    allowed = ", ".join(sorted(VALID_RISK_LEVELS))
    raise ValueError(f"Expected '{name}' in .csr/config.json to be one of {allowed}, got {value!r}")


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
        provider=_require_str(scm_data.get("provider", "github"), "scm.provider"),
        plugin_module=_require_optional_str(
            scm_data.get("plugin_module", None), "scm.plugin_module"
        ),
        options=dict(scm_options),
    )

    aa_data = _require_dict(data.get("auto_approve"), "auto_approve")
    raw_exclude_paths = aa_data.get("exclude_paths", [])
    if raw_exclude_paths is None:
        exclude_paths: list[str] = []
    else:
        exclude_paths = _require_str_list(raw_exclude_paths, "auto_approve.exclude_paths")
    auto_approve = AutoApproveConfig(
        enabled=_require_bool(aa_data.get("enabled", True), "auto_approve.enabled"),
        max_risk=_require_risk_level(aa_data.get("max_risk", "CRITICAL"), "auto_approve.max_risk"),
        exclude_paths=exclude_paths,
    )

    mem_data = _require_dict(data.get("memory"), "memory")
    memory = MemoryConfig(
        dismiss_threshold=_require_positive_int(
            mem_data.get("dismiss_threshold", 3), "memory.dismiss_threshold"
        ),
        ignore_threshold=_require_positive_int(
            mem_data.get("ignore_threshold", 5), "memory.ignore_threshold"
        ),
    )

    slicer_data = _require_dict(data.get("slicer"), "slicer")
    slicer = SlicerConfig(
        max_files=_require_positive_int(
            slicer_data.get("max_files", 15), "slicer.max_files"
        ),
        max_lines=_require_positive_int(
            slicer_data.get("max_lines", 499), "slicer.max_lines"
        ),
        tail_slack_lines=_require_non_negative_int(
            slicer_data.get("tail_slack_lines", 50), "slicer.tail_slack_lines"
        ),
    )

    ignore_patterns = data.get("ignore_patterns")
    if ignore_patterns is None:
        resolved_ignores = list(DEFAULT_IGNORE_PATTERNS)
    else:
        resolved_ignores = _require_str_list(ignore_patterns, "ignore_patterns")

    raw_constitution_files = data.get("constitution_files")
    if raw_constitution_files is None:
        resolved_constitution = list(DEFAULT_CONSTITUTION_FILES)
    else:
        resolved_constitution = [
            _normalize_rel_path(item)
            for item in _require_str_list(raw_constitution_files, "constitution_files")
        ]

    constitution_max_chars = _require_positive_int(
        data.get("constitution_max_chars", DEFAULT_CONSTITUTION_MAX_CHARS),
        "constitution_max_chars",
    )
    auto_resolve_addressed = _require_bool(
        data.get("auto_resolve_addressed", False),
        "auto_resolve_addressed",
    )

    return CSRConfig(
        scm=scm,
        auto_approve=auto_approve,
        memory=memory,
        slicer=slicer,
        ignore_patterns=resolved_ignores,
        strictness=_require_strictness(data.get("strictness", 2), "strictness"),
        pass2_model=_require_optional_str(data.get("pass2_model", None), "pass2_model"),
        max_concurrency=_require_positive_int(
            data.get("max_concurrency", 4), "max_concurrency"
        ),
        constitution_files=resolved_constitution,
        constitution_max_chars=constitution_max_chars,
        auto_resolve_addressed=auto_resolve_addressed,
    )


def load_base_constitution(
    repo_root: str,
    base_sha: str | None,
    config: CSRConfig,
    base_rules_md: str,
) -> tuple[str, str, list[str]]:
    """Load positive repository rules from ``base_sha`` separated from auto-suppressed rules.

    Returns ``(base_positive_rules_md, base_suppressed_rules_md, constitution_sources)``.
    All files are read strictly via ``read_base_file(..., base_sha, ...)`` so PR head
    edits can never tamper with positive repository rules.
    """
    manual_rules_md, auto_rules_md = split_rules_md(base_rules_md)
    sections: list[str] = []
    sources: list[str] = []

    if manual_rules_md:
        sections.append(f"### .csr/rules.md\n\n{manual_rules_md}")
        sources.append(".csr/rules.md")

    seen_paths: set[str] = {".csr/rules.md"}
    for raw_path in config.constitution_files:
        norm_path = _normalize_rel_path(raw_path)
        if norm_path in seen_paths:
            continue
        seen_paths.add(norm_path)
        content = read_base_file(repo_root, base_sha, norm_path)
        if content is None or not content.strip():
            continue
        sections.append(f"### {norm_path}\n\n{content.strip()}")
        sources.append(norm_path)

    combined = "\n\n---\n\n".join(sections)
    max_chars = max(1, int(config.constitution_max_chars))
    if len(combined) > max_chars:
        suffix = "\n\n...(truncated to constitution_max_chars)"
        if max_chars <= len(suffix):
            combined = combined[:max_chars]
        else:
            combined = combined[: max_chars - len(suffix)].rstrip() + suffix
    return combined, auto_rules_md, sources
