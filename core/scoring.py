"""Deterministic 0-5 confidence scorer and auto-approve policy evaluator."""

from __future__ import annotations

import fnmatch
import posixpath
import re
from functools import lru_cache
from pathlib import PurePosixPath

from core.config import AutoApproveConfig
from core.models import (
    AutoApproveDecision,
    PRInfo,
    SCMCapabilities,
    ScoreResult,
    TrackedFinding,
)
from core.state import OPEN_STATUSES

RISK_RANKS: dict[str, int] = {
    "LOW": 1,
    "MEDIUM": 2,
    "HIGH": 3,
    "CRITICAL": 4,
}
_CRITICAL_P0_CATEGORIES: frozenset[str] = frozenset({"security", "data-loss"})
_GLOB_META_RE = re.compile(r"[*?[]")


def risk_rank(level: str) -> int:
    """Map a risk label (LOW/MEDIUM/HIGH/CRITICAL) to its numeric rank."""
    upper = level.strip().upper()
    if upper not in RISK_RANKS:
        raise ValueError(f"Unknown risk level: {level!r}")
    return RISK_RANKS[upper]


def _normalize_category(category: str) -> str:
    return re.sub(r"[\s_]+", "-", category.strip().lower()).strip("-")


def compute_score(open_findings: list[TrackedFinding]) -> ScoreResult:
    """Compute the deterministic 1-5 confidence score from tracked findings."""
    blocking_counts = {"P0": 0, "P1": 0, "P2": 0}
    advisory_count = 0
    has_critical_p0 = False

    for finding in open_findings:
        if finding.status.strip().lower() not in OPEN_STATUSES:
            continue
        severity = finding.severity.strip().upper()
        scope = finding.diff_scope.strip().lower()
        if scope == "outside_diff" and severity == "P2":
            advisory_count += 1
            continue
        if severity in blocking_counts:
            blocking_counts[severity] += 1
            if severity == "P0" and _normalize_category(finding.category) in _CRITICAL_P0_CATEGORIES:
                has_critical_p0 = True

    p0_count = blocking_counts["P0"]
    p1_count = blocking_counts["P1"]
    p2_count = blocking_counts["P2"]

    if p0_count >= 2 or has_critical_p0:
        score = 1
        verdict = "Critical problems — major rethink needed"
        merge_allowed = False
    elif p0_count == 1 or p1_count >= 3:
        score = 2
        verdict = "Significant bugs — needs rework"
        merge_allowed = False
    elif p1_count >= 1:
        score = 3
        verdict = "Implementation issues — address feedback first"
        merge_allowed = False
    elif p2_count >= 1:
        score = 4
        verdict = "Minor polish needed — small fixes recommended"
        merge_allowed = False
    else:
        score = 5
        verdict = "Production ready — merge allowed"
        merge_allowed = True

    return ScoreResult(
        score=score,
        verdict=verdict,
        merge_allowed=merge_allowed,
        blocking_counts=blocking_counts,
        advisory_count=advisory_count,
    )


def _normalize_posix_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned.lstrip("/"))
    return "" if norm == "." else norm


@lru_cache(maxsize=256)
def _compile_path_glob(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["\\A"]
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == n:
            parts.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape("["))
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                elif stuff.startswith("^"):
                    stuff = "\\" + stuff
                parts.append(f"[{stuff}]")
                i = j + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    parts.append("\\Z")
    return re.compile("".join(parts))


def _matches_exclude_pattern(path: str, pattern: str) -> bool:
    norm_path = _normalize_posix_path(path)
    raw_pat = pattern.strip().replace("\\", "/")
    if not norm_path or not raw_pat:
        return False

    trailing_slash = raw_pat.endswith("/")
    norm_pat = _normalize_posix_path(raw_pat.rstrip("/"))
    if not norm_pat:
        return False

    if not _GLOB_META_RE.search(norm_pat):
        if trailing_slash:
            return norm_path.startswith(f"{norm_pat}/")
        return norm_path == norm_pat or norm_path.startswith(f"{norm_pat}/")

    if trailing_slash:
        norm_pat = f"{norm_pat}/**"
    if "/" not in norm_pat:
        return fnmatch.fnmatchcase(PurePosixPath(norm_path).name, norm_pat)
    return _compile_path_glob(norm_pat).match(norm_path) is not None


def evaluate_auto_approve(
    score_result: ScoreResult,
    pr_info: PRInfo,
    current_head_sha: str,
    changed_paths: list[str],
    risk_level: str,
    config: AutoApproveConfig,
    capabilities: SCMCapabilities,
    open_findings: list[TrackedFinding],
) -> AutoApproveDecision:
    """Evaluate all security and policy guards before calling ``approve_pr``."""
    reasons: list[str] = []

    if not config.enabled:
        reasons.append("auto_approve is disabled in config")
    if not capabilities.supports_approve:
        reasons.append("SCM adapter does not support approve_pr")
    if score_result.score != 5:
        reasons.append(f"confidence score is {score_result.score}/5 (requires 5/5)")
    if pr_info.state.strip().upper() != "OPEN":
        reasons.append(f"PR state is {pr_info.state!r} (requires 'OPEN')")
    if pr_info.is_draft:
        reasons.append("PR is a draft")
    if not current_head_sha or not pr_info.head_sha or current_head_sha != pr_info.head_sha:
        reasons.append("PR head SHA moved since review started")

    try:
        actual_rank = risk_rank(risk_level)
    except ValueError:
        reasons.append(f"unknown risk level {risk_level!r}")
        actual_rank = None
    try:
        ceiling_rank = risk_rank(config.max_risk)
    except ValueError:
        reasons.append(f"unknown max_risk {config.max_risk!r}")
        ceiling_rank = None
    if actual_rank is not None and ceiling_rank is not None and actual_rank > ceiling_rank:
        reasons.append(
            f"risk level {risk_level.strip().upper()} exceeds max_risk {config.max_risk.strip().upper()}"
        )

    disputed_ids = [
        f.id for f in open_findings if f.status.strip().lower() == "author_disputed_p0"
    ]
    if disputed_ids:
        reasons.append(f"unresolved author-disputed P0 findings: {', '.join(disputed_ids)}")

    matched_paths: list[str] = []
    for path in changed_paths:
        if any(_matches_exclude_pattern(path, pat) for pat in config.exclude_paths):
            if path not in matched_paths:
                matched_paths.append(path)
    if matched_paths:
        reasons.append(f"changed paths match exclude_paths: {', '.join(matched_paths)}")

    return AutoApproveDecision(should_approve=not reasons, reasons=reasons)
