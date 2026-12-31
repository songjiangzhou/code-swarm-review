"""Deterministic 0-5 confidence scorer and auto-approve policy evaluator."""

from __future__ import annotations

import fnmatch
import posixpath
import re
from functools import lru_cache
from pathlib import PurePosixPath

from core.config_schema import AutoApproveConfig
from core.models import (
    AutoApproveDecision,
    PRInfo,
    ReviewState,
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
_CRITICAL_P0_CATEGORIES: frozenset[str] = frozenset(
    {
        "security",
        "data-loss",
        "data-corruption",
        "auth-bypass",
        "authentication-bypass",
        "authorization-bypass",
        "privilege-escalation",
        "sql-injection",
        "command-injection",
        "code-injection",
        "injection",
        "xss",
        "ssrf",
        "csrf",
        "rce",
        "path-traversal",
        "secret-leak",
        "credential-leak",
    }
)
_GLOB_META_RE = re.compile(r"[*?[]")
_CLASS_ESCAPE_CHARS: frozenset[str] = frozenset("\\[]-^&~|")
_NEVER_MATCH_RE = re.compile(r"(?!)")


def risk_rank(level: str) -> int:
    """Map a risk label (LOW/MEDIUM/HIGH/CRITICAL) to its numeric rank."""
    upper = level.strip().upper()
    if upper not in RISK_RANKS:
        raise ValueError(f"Unknown risk level: {level!r}")
    return RISK_RANKS[upper]


def _normalize_category(category: str) -> str:
    norm = re.sub(r"[\s_]+", "-", category.strip().lower())
    return re.sub(r"-+", "-", norm).strip("-")


def _is_critical_p0_category(category: str) -> bool:
    norm = _normalize_category(category)
    if norm in _CRITICAL_P0_CATEGORIES:
        return True
    return (
        norm.startswith("security-")
        or norm.endswith("-security")
        or norm.endswith("-injection")
        or "data-loss" in norm
        or "data-corruption" in norm
    )


def _validate_strictness(strictness: int) -> int:
    if isinstance(strictness, bool) or not isinstance(strictness, int) or strictness not in (1, 2, 3):
        raise ValueError(f"Expected strictness to be 1, 2, or 3, got {strictness!r}")
    return strictness


def is_blocking_finding(finding: TrackedFinding, strictness: int = 2) -> bool:
    """Return True if an open finding blocks merge under ``strictness`` (1–3).

    - ``strictness == 1`` (verbose): P0, P1, and ``in_diff`` P2 block merge.
    - ``strictness >= 2`` (balanced / critical-only): only P0 and P1 block merge;
      all P2 findings are non-blocking advisory notes.
    """
    level = _validate_strictness(strictness)
    severity = finding.severity.strip().upper()
    if severity in ("P0", "P1"):
        return True
    if severity == "P2":
        return level == 1 and finding.diff_scope.strip().lower() == "in_diff"
    return False


def compute_score(
    open_findings: list[TrackedFinding],
    *,
    strictness: int = 2,
) -> ScoreResult:
    """Compute the deterministic 1-5 confidence score from tracked findings."""
    level = _validate_strictness(strictness)
    blocking_counts = {"P0": 0, "P1": 0, "P2": 0}
    advisory_count = 0
    has_critical_p0 = False

    for finding in open_findings:
        if finding.status.strip().lower() not in OPEN_STATUSES:
            continue
        severity = finding.severity.strip().upper()
        if severity == "P2" and not is_blocking_finding(finding, strictness=level):
            advisory_count += 1
            continue
        if severity in blocking_counts:
            blocking_counts[severity] += 1
            if severity == "P0" and _is_critical_p0_category(finding.category):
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


def _escape_class_char(ch: str) -> str:
    return f"\\{ch}" if ch in _CLASS_ESCAPE_CHARS else ch


def _translate_glob_bracket(stuff: str) -> str:
    """Translate a POSIX glob ``[...]`` body into a ``/``-safe, warning-free regex fragment."""
    negated = stuff.startswith("!")
    body = stuff[1:] if negated else stuff
    tokens: list[str] = []
    idx = 0
    length = len(body)
    while idx < length:
        if idx + 2 < length and body[idx + 1] == "-":
            lo_ch = body[idx]
            hi_ch = body[idx + 2]
            if ord(lo_ch) <= ord(hi_ch):
                tokens.append(f"{_escape_class_char(lo_ch)}-{_escape_class_char(hi_ch)}")
            idx += 3
        else:
            tokens.append(_escape_class_char(body[idx]))
            idx += 1

    if not tokens:
        return "[^/]" if negated else "(?!)"
    joined = "".join(tokens)
    if negated:
        return f"[^/{joined}]"
    return f"(?!/)[{joined}]"


@lru_cache(maxsize=256)
def _compile_path_glob(pattern: str, dir_only: bool = False) -> re.Pattern[str]:
    parts: list[str] = ["\\A"]
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            parts.append("(?:.+/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == n:
            parts.append("/.*" if dir_only else "(?:/.*)?")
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
            if j < n and pattern[j] == "!":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                parts.append(re.escape("["))
                i += 1
            else:
                parts.append(_translate_glob_bracket(pattern[i + 1 : j]))
                i = j + 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    if dir_only and not pattern.endswith("/**"):
        parts.append("/.*")
    parts.append("\\Z")
    try:
        return re.compile("".join(parts))
    except re.error:
        return _NEVER_MATCH_RE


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
        return _compile_path_glob(norm_pat, dir_only=True).match(norm_path) is not None
    if "/" not in norm_pat:
        return fnmatch.fnmatchcase(PurePosixPath(norm_path).name, norm_pat)
    return _compile_path_glob(norm_pat, dir_only=False).match(norm_path) is not None


def evaluate_auto_approve(
    score_result: ScoreResult,
    pr_info: PRInfo,
    current_head_sha: str,
    changed_paths: list[str],
    risk_level: str,
    config: AutoApproveConfig,
    capabilities: SCMCapabilities,
    open_findings: list[TrackedFinding],
    *,
    strictness: int = 2,
    viewer_login: str | None = None,
) -> AutoApproveDecision:
    """Evaluate all security and policy guards before calling ``approve_pr``."""
    level = _validate_strictness(strictness)
    reasons: list[str] = []

    if not config.enabled:
        reasons.append("auto_approve is disabled in config")
    if not capabilities.supports_approve:
        reasons.append("SCM adapter does not support approve_pr")
    if score_result.score != 5 or not score_result.merge_allowed:
        reasons.append(f"confidence score is {score_result.score}/5 (requires 5/5)")
    if pr_info.state.strip().upper() != "OPEN":
        reasons.append(f"PR state is {pr_info.state!r} (requires 'OPEN')")
    if pr_info.is_draft:
        reasons.append("PR is a draft")
    norm_viewer = (viewer_login or "").strip().lower()
    norm_author = pr_info.author_login.strip().lower()
    if norm_viewer and norm_author and norm_viewer == norm_author:
        reasons.append("skipped_self_pr: authenticated viewer is the PR author")
    cur_sha = current_head_sha.strip()
    pr_sha = pr_info.head_sha.strip()
    if not cur_sha or not pr_sha or cur_sha != pr_sha:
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

    if open_findings:
        recomputed = compute_score(open_findings, strictness=level)
        if (
            (recomputed.score != 5 or not recomputed.merge_allowed)
            and score_result.score == 5
            and score_result.merge_allowed
        ):
            reasons.append(
                f"open findings contain unresolved blocking issues (recomputed score {recomputed.score}/5)"
            )

    matched_paths: list[str] = []
    for path in changed_paths:
        if (
            any(_matches_exclude_pattern(path, pat) for pat in config.exclude_paths)
            and path not in matched_paths
        ):
            matched_paths.append(path)
    if matched_paths:
        reasons.append(f"changed paths match exclude_paths: {', '.join(matched_paths)}")

    return AutoApproveDecision(should_approve=not reasons, reasons=reasons)


def detect_local_oscillation_warnings(
    prior_state: ReviewState,
    current_findings: list[TrackedFinding],
    *,
    round_num: int,
    mode: str,
    strictness: int = 2,
) -> list[str]:
    """Detect adjacent-round fix-A-spawn-B oscillation in the same ``(file, category)`` bucket.

    Returns human-readable Chinese warning strings for the PR summary without mutating
    scores, blocking decisions, or P0 protection.
    """
    level = _validate_strictness(strictness)
    if round_num < 2 or mode.strip().upper() != "INCREMENTAL":
        return []

    current_by_id = {f.id: f for f in current_findings}
    newly_addressed: dict[tuple[str, str], list[TrackedFinding]] = {}
    for prior_f in prior_state.findings:
        if prior_f.status.strip().lower() not in OPEN_STATUSES:
            continue
        if not is_blocking_finding(prior_f, strictness=level):
            continue
        curr_f = current_by_id.get(prior_f.id)
        if curr_f is None or curr_f.status.strip().lower() != "addressed":
            continue
        norm_file = _normalize_posix_path(prior_f.file)
        norm_cat = _normalize_category(prior_f.category)
        if not norm_file or not norm_cat:
            continue
        newly_addressed.setdefault((norm_file, norm_cat), []).append(prior_f)

    if not newly_addressed:
        return []

    newly_opened: dict[tuple[str, str], list[TrackedFinding]] = {}
    for curr_f in current_findings:
        if curr_f.status.strip().lower() not in OPEN_STATUSES:
            continue
        if curr_f.round_introduced != round_num:
            continue
        if curr_f.severity.strip().upper() == "P0":
            continue
        if not is_blocking_finding(curr_f, strictness=level):
            continue
        norm_file = _normalize_posix_path(curr_f.file)
        norm_cat = _normalize_category(curr_f.category)
        if not norm_file or not norm_cat:
            continue
        newly_opened.setdefault((norm_file, norm_cat), []).append(curr_f)

    warnings: list[str] = []
    for key in sorted(newly_addressed.keys() & newly_opened.keys()):
        norm_file, norm_cat = key
        addr_items = newly_addressed[key]
        new_items = newly_opened[key]
        matched_a_ids = sorted(
            {
                a.id
                for a in addr_items
                if any(b.id != a.id and b.fp.strip() != a.fp.strip() for b in new_items)
            }
        )
        matched_b_ids = sorted(
            {
                b.id
                for b in new_items
                if any(a.id != b.id and a.fp.strip() != b.fp.strip() for a in addr_items)
            }
        )
        if not matched_a_ids or not matched_b_ids:
            continue
        a_label = ", ".join(matched_a_ids)
        b_label = ", ".join(matched_b_ids)
        warnings.append(
            f"第 {round_num} 轮 `{norm_file}`（`{norm_cat}`）出现 {a_label} → {b_label}："
            "疑似局部正则/启发式震荡，请人工裁定边界，停止微调白名单。"
        )
    return warnings
