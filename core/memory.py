"""Pure cross-PR noise memory engine, P0 guard, and daily digest renderer (L2 domain core)."""

from __future__ import annotations

import copy
import posixpath
import re
from typing import Any

from core.config_schema import MemoryConfig
from core.models import FeedbackRecord, MemoryPattern, NoiseMemory
from core.slicer import parse_unified_diff

_ADOPTION_LINE_WINDOW = 3
_MAX_HUNK_EXCERPT_LINES = 40
_VALID_OUTCOMES = frozenset(
    {
        "ADOPTED",
        "DISMISSED_EXPLICIT",
        "DISPUTED_FALSE_POSITIVE",
        "IGNORED_IMPLICIT",
    }
)


def _normalize_posix_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned.lstrip("/"))
    if norm == ".":
        return ""
    return norm


def _normalize_category(category: str) -> str:
    norm = re.sub(r"[\s_]+", "-", category.strip().lower())
    return re.sub(r"-+", "-", norm).strip("-")


def _normalize_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def _ranges_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start <= b_end and b_start <= a_end


def compute_adoption_evidence(
    finding_file: str,
    start_line: int,
    end_line: int,
    diff_text: str,
) -> dict[str, Any]:
    """Check whether ``diff_text`` touches lines near ``finding_file:start_line..end_line``."""
    norm_finding = _normalize_posix_path(finding_file)
    if not norm_finding or not diff_text:
        return {"touched_lines_changed": False, "hunk_excerpt": ""}

    if start_line <= 0 and end_line <= 0:
        return {"touched_lines_changed": False, "hunk_excerpt": ""}
    if start_line <= 0:
        start_line = end_line
    elif end_line <= 0:
        end_line = start_line

    lo = min(start_line, end_line)
    hi = max(start_line, end_line)
    win_start = max(1, lo - _ADOPTION_LINE_WINDOW)
    win_end = hi + _ADOPTION_LINE_WINDOW

    excerpt_lines: list[str] = []
    for file_diff in parse_unified_diff(diff_text):
        candidates = {_normalize_posix_path(file_diff.path)}
        if file_diff.old_path:
            candidates.add(_normalize_posix_path(file_diff.old_path))
        if norm_finding not in candidates:
            continue

        for hunk in file_diff.hunks:
            new_start = hunk.new_start
            new_end = hunk.new_start + max(hunk.new_count - 1, 0)
            old_start = hunk.old_start
            old_end = hunk.old_start + max(hunk.old_count - 1, 0)
            if _ranges_overlap(new_start, new_end, win_start, win_end) or _ranges_overlap(
                old_start, old_end, win_start, win_end
            ):
                excerpt_lines.append(hunk.header)
                excerpt_lines.extend(hunk.lines)

    if not excerpt_lines:
        return {"touched_lines_changed": False, "hunk_excerpt": ""}

    return {
        "touched_lines_changed": True,
        "hunk_excerpt": "\n".join(excerpt_lines[:_MAX_HUNK_EXCERPT_LINES]),
    }


def _dedupe_append(items: list[str], value: str) -> None:
    cleaned = value.strip()
    if cleaned and cleaned not in items:
        items.append(cleaned)


def update_noise_memory(
    memory: NoiseMemory,
    records: list[FeedbackRecord],
    config: MemoryConfig,
) -> tuple[NoiseMemory, list[MemoryPattern]]:
    """Idempotently fold feedback records into a new ``NoiseMemory`` with P0 guard.

    Returns ``(updated_memory, changed_patterns)`` without mutating ``memory``.
    """
    if (
        isinstance(config.dismiss_threshold, bool)
        or not isinstance(config.dismiss_threshold, int)
        or config.dismiss_threshold < 1
    ):
        raise ValueError(
            f"MemoryConfig.dismiss_threshold must be >= 1, got {config.dismiss_threshold!r}"
        )
    if (
        isinstance(config.ignore_threshold, bool)
        or not isinstance(config.ignore_threshold, int)
        or config.ignore_threshold < 1
    ):
        raise ValueError(
            f"MemoryConfig.ignore_threshold must be >= 1, got {config.ignore_threshold!r}"
        )

    updated = copy.deepcopy(memory)
    seen_processed = {item.strip() for item in updated.processed_findings if isinstance(item, str)}
    seen_calibration = {
        (str(entry.get("pr_id", "")).strip(), str(entry.get("finding_id", "")).strip())
        for entry in updated.false_positive_calibration
        if isinstance(entry, dict)
    }
    protected_p0_keys = {
        str(entry.get("pattern_key", ""))
        for entry in updated.false_positive_calibration
        if isinstance(entry, dict)
        and str(entry.get("severity", "")).upper() == "P0"
        and entry.get("pattern_key")
    } | {key for key, pat in updated.patterns.items() if pat.has_p0}

    initial_statuses: dict[str, str] = {}
    touched_order: list[str] = []

    # Enforce P0 Never-Suppress Guard on any pre-existing protected patterns.
    for p_key, pat in updated.patterns.items():
        if pat.has_p0 or p_key in protected_p0_keys:
            if p_key not in initial_statuses:
                initial_statuses[p_key] = pat.status
                touched_order.append(p_key)
            pat.has_p0 = True
            if pat.status != "active":
                pat.status = "active"

    for rec in records:
        pr_id = rec.pr_id.strip()
        finding_id = rec.finding_id.strip()
        key = f"{pr_id}:{finding_id}"
        if key in seen_processed:
            continue

        outcome = rec.outcome.strip().upper()
        if outcome not in _VALID_OUTCOMES:
            raise ValueError(f"Unsupported feedback outcome: {rec.outcome!r}")

        severity = rec.severity.strip().upper()
        is_p0 = severity == "P0"
        norm_category = _normalize_category(rec.category)
        norm_path_glob = _normalize_posix_path(rec.path_glob)
        norm_pattern_slug = _normalize_slug(rec.pattern_slug)
        pattern_key = f"{norm_category}|{norm_path_glob}|{norm_pattern_slug}"

        pattern = updated.patterns.get(pattern_key)
        if pattern is None:
            pattern = MemoryPattern(
                pattern_key=pattern_key,
                category=norm_category,
                path_glob=norm_path_glob,
                pattern_slug=norm_pattern_slug,
                summary=rec.summary.strip(),
            )
            updated.patterns[pattern_key] = pattern
        elif not pattern.summary and rec.summary.strip():
            pattern.summary = rec.summary.strip()

        if pattern_key not in initial_statuses:
            initial_statuses[pattern_key] = pattern.status
            touched_order.append(pattern_key)

        pattern.shown += 1
        if outcome == "ADOPTED":
            pattern.adopted += 1
        elif outcome in ("DISMISSED_EXPLICIT", "DISPUTED_FALSE_POSITIVE"):
            pattern.dismissed += 1
        elif outcome == "IGNORED_IMPLICIT":
            pattern.ignored += 1

        pattern.thumbs_up += max(0, rec.thumbs_up)
        pattern.thumbs_down += max(0, rec.thumbs_down)
        _dedupe_append(pattern.sample_prs, pr_id)
        _dedupe_append(pattern.rationales, rec.human_rationale)

        if is_p0:
            pattern.has_p0 = True
            protected_p0_keys.add(pattern_key)
            if outcome == "DISPUTED_FALSE_POSITIVE":
                cal_pair = (pr_id, finding_id)
                if cal_pair not in seen_calibration:
                    updated.false_positive_calibration.append(
                        {
                            "key": key,
                            "pr_id": pr_id,
                            "finding_id": finding_id,
                            "pattern_key": pattern_key,
                            "severity": "P0",
                            "category": norm_category,
                            "path_glob": norm_path_glob,
                            "pattern_slug": norm_pattern_slug,
                            "summary": rec.summary.strip(),
                            "rationale": rec.human_rationale.strip(),
                        }
                    )
                    seen_calibration.add(cal_pair)

        seen_processed.add(key)
        updated.processed_findings.append(key)

    # Derive final status once per touched pattern from aggregated counts so
    # convergence is strictly independent of record ordering within a batch.
    for p_key in touched_order:
        pattern = updated.patterns[p_key]
        if pattern.has_p0 or p_key in protected_p0_keys:
            # P0 Never-Suppress Guard: critical defect classes stay active.
            pattern.has_p0 = True
            pattern.status = "active"
        else:
            re_enabled = pattern.adopted > (pattern.dismissed + pattern.thumbs_down)
            should_suppress = (
                (pattern.dismissed + pattern.thumbs_down) >= config.dismiss_threshold
                or (pattern.ignored >= config.ignore_threshold and pattern.adopted == 0)
            )
            if initial_statuses[p_key] == "suppressed":
                pattern.status = "active" if re_enabled else "suppressed"
            else:
                pattern.status = (
                    "suppressed" if (should_suppress and not re_enabled) else "active"
                )

    changed = [
        updated.patterns[k]
        for k in touched_order
        if updated.patterns[k].status != initial_statuses[k]
    ]
    return updated, changed


def render_daily_digest(
    date_str: str,
    target_branch: str,
    pr_count: int,
    records: list[FeedbackRecord],
    promoted: list[MemoryPattern],
) -> tuple[str, str]:
    """Render the daily feedback digest Markdown and conventional commit message."""
    total = len(records)
    adopted = 0
    dismissed = 0
    false_positives = 0
    ignored = 0
    fp_records: list[FeedbackRecord] = []

    for rec in records:
        outcome = rec.outcome.strip().upper()
        if outcome == "ADOPTED":
            adopted += 1
        elif outcome == "DISMISSED_EXPLICIT":
            dismissed += 1
        elif outcome == "DISPUTED_FALSE_POSITIVE":
            false_positives += 1
            fp_records.append(rec)
        elif outcome == "IGNORED_IMPLICIT":
            ignored += 1

    adoption_rate = (adopted / total * 100.0) if total else 0.0
    dismissal_rate = (dismissed / total * 100.0) if total else 0.0

    lines: list[str] = [
        f"# Daily Review Feedback Digest — {date_str} ({target_branch})",
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Merged PRs | {pr_count} |",
        f"| Total Findings | {total} |",
        f"| Adopted | {adopted} |",
        f"| Adoption Rate | {adoption_rate:.1f}% |",
        f"| Dismissed (Explicit) | {dismissed} |",
        f"| Dismissal Rate | {dismissal_rate:.1f}% |",
        f"| False Positives (Disputed) | {false_positives} |",
        f"| Ignored (Implicit) | {ignored} |",
        "",
        "## Newly Promoted / Updated Rules",
        "",
    ]

    if not promoted:
        lines.append("- _No rules promoted or re-enabled._")
    else:
        for pat in promoted:
            summary = pat.summary or pat.pattern_slug
            lines.append(
                f"- [{pat.status}] `{pat.pattern_key}` — {summary} "
                f"(dismissed={pat.dismissed}, thumbs_down={pat.thumbs_down}, "
                f"ignored={pat.ignored}, adopted={pat.adopted})"
            )

    lines.extend(["", "## Top False-Positive Causes", ""])
    if not fp_records:
        lines.append("- _None recorded._")
    else:
        for rec in fp_records:
            detail = (
                f"- [{rec.severity.strip().upper()}] `{rec.category}` "
                f"({rec.path_glob}) — {rec.summary}"
            )
            if rec.human_rationale.strip():
                detail += f" | Rationale: {rec.human_rationale.strip()}"
            lines.append(detail)

    report_md = "\n".join(lines) + "\n"

    subject = f"chore(csr): sync review feedback memory for {date_str} ({target_branch})"
    body = (
        f"Processed {pr_count} merged PR(s) and {total} finding(s): "
        f"adoption={adoption_rate:.1f}%, dismissal={dismissal_rate:.1f}%, "
        f"false_positives={false_positives}, rule_changes={len(promoted)}."
    )
    commit_msg = f"{subject}\n\n{body}\n"
    return report_md, commit_msg
