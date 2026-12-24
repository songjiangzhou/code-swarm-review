"""Idempotent cross-PR noise memory, P0 guard, rules sync, and daily digest."""

from __future__ import annotations

import copy
import json
import posixpath
import re
from pathlib import Path

from core.config import MemoryConfig
from core.models import FeedbackRecord, MemoryPattern, NoiseMemory, to_dict
from core.slicer import parse_unified_diff

AUTO_RULES_START = "<!-- csr:auto-rules:start -->"
AUTO_RULES_END = "<!-- csr:auto-rules:end -->"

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


def load_noise_memory(path: str) -> NoiseMemory:
    """Load ``NoiseMemory`` from JSON, returning empty memory if the file is absent."""
    target = Path(path)
    if not target.exists():
        return NoiseMemory()

    raw = target.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in noise memory '{path}': {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in noise memory '{path}'")
    if "patterns" in data:
        if not isinstance(data["patterns"], dict):
            raise ValueError(f"Expected object for 'patterns' in noise memory '{path}'")
        str_fields = ("pattern_key", "category", "path_glob", "pattern_slug", "summary", "status")
        int_fields = ("shown", "adopted", "dismissed", "ignored", "thumbs_up", "thumbs_down")
        list_str_fields = ("sample_prs", "rationales")
        for pat_key, pat_val in data["patterns"].items():
            if not isinstance(pat_key, str) or not isinstance(pat_val, dict):
                raise ValueError(
                    f"Expected object for pattern '{pat_key}' in noise memory '{path}'"
                )
            for fname in str_fields:
                if fname in pat_val and not isinstance(pat_val[fname], str):
                    raise ValueError(
                        f"Expected string for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            for fname in int_fields:
                if fname in pat_val and (
                    isinstance(pat_val[fname], bool)
                    or not isinstance(pat_val[fname], int)
                    or pat_val[fname] < 0
                ):
                    raise ValueError(
                        f"Expected non-negative integer for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            for fname in list_str_fields:
                if fname in pat_val and (
                    not isinstance(pat_val[fname], list)
                    or not all(isinstance(item, str) for item in pat_val[fname])
                ):
                    raise ValueError(
                        f"Expected list of strings for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            if "has_p0" in pat_val and not isinstance(pat_val["has_p0"], bool):
                raise ValueError(
                    f"Expected boolean for 'patterns.{pat_key}.has_p0' in noise memory '{path}'"
                )
    if "processed_findings" in data and (
        not isinstance(data["processed_findings"], list)
        or not all(isinstance(item, str) for item in data["processed_findings"])
    ):
        raise ValueError(
            f"Expected list of strings for 'processed_findings' in noise memory '{path}'"
        )
    if "false_positive_calibration" in data and (
        not isinstance(data["false_positive_calibration"], list)
        or not all(isinstance(item, dict) for item in data["false_positive_calibration"])
    ):
        raise ValueError(
            f"Expected list of objects for 'false_positive_calibration' in noise memory '{path}'"
        )

    return NoiseMemory.from_dict(data)


def save_noise_memory(memory: NoiseMemory, path: str) -> None:
    """Persist ``NoiseMemory`` as deterministic sorted JSON with a trailing newline."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(to_dict(memory), indent=2, sort_keys=True) + "\n"
    target.write_text(payload, encoding="utf-8")


def compute_adoption_evidence(
    finding_file: str,
    start_line: int,
    end_line: int,
    diff_text: str,
) -> dict:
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
        elif outcome == "DISMISSED_EXPLICIT":
            pattern.dismissed += 1
        elif outcome == "DISPUTED_FALSE_POSITIVE":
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

        if is_p0 or pattern.has_p0 or pattern_key in protected_p0_keys:
            # P0 Never-Suppress Guard: critical defect classes stay active.
            pattern.has_p0 = True
            pattern.status = "active"
        else:
            re_enabled = pattern.adopted > (pattern.dismissed + pattern.thumbs_down)
            should_suppress = (
                (pattern.dismissed + pattern.thumbs_down) >= config.dismiss_threshold
                or (pattern.ignored >= config.ignore_threshold and pattern.adopted == 0)
            )
            if pattern.status == "suppressed":
                pattern.status = "active" if re_enabled else "suppressed"
            else:
                pattern.status = (
                    "suppressed" if (should_suppress and not re_enabled) else "active"
                )

        seen_processed.add(key)
        updated.processed_findings.append(key)

    changed = [
        updated.patterns[k]
        for k in touched_order
        if updated.patterns[k].status != initial_statuses[k]
    ]
    return updated, changed


def _sanitize_markdown_inline(text: object) -> str:
    """Collapse whitespace/newlines and neutralize HTML comment delimiters."""
    cleaned = re.sub(r"\s+", " ", str(text))
    cleaned = cleaned.replace("<!--", "[!--").replace("-->", "--]")
    return cleaned.strip()


def _build_auto_rules_block(memory: NoiseMemory) -> str:
    lines: list[str] = [
        AUTO_RULES_START,
        "## Auto-Managed Review Rules",
        "",
        "_Managed by code-swarm-review feedback sync. Manual edits inside this block will be overwritten._",
        "",
        "### Suppressed Noise Patterns",
        "",
    ]

    protected_p0_keys = {
        str(entry.get("pattern_key", ""))
        for entry in memory.false_positive_calibration
        if isinstance(entry, dict)
        and str(entry.get("severity", "")).upper() == "P0"
        and entry.get("pattern_key")
    }
    suppressed = sorted(
        (
            pat
            for pat in memory.patterns.values()
            if pat.status == "suppressed"
            and not pat.has_p0
            and pat.pattern_key not in protected_p0_keys
        ),
        key=lambda pat: pat.pattern_key,
    )
    if not suppressed:
        lines.append("- _None currently suppressed._")
    else:
        for pat in suppressed:
            stats = (
                f"dismissed={pat.dismissed}, thumbs_down={pat.thumbs_down}, "
                f"ignored={pat.ignored}, adopted={pat.adopted}"
            )
            cat_safe = _sanitize_markdown_inline(pat.category)
            glob_safe = _sanitize_markdown_inline(pat.path_glob)
            slug_safe = _sanitize_markdown_inline(pat.pattern_slug)
            pattern_key = (
                _sanitize_markdown_inline(pat.pattern_key)
                or f"{cat_safe}|{glob_safe}|{slug_safe}"
            )
            summary = _sanitize_markdown_inline(pat.summary) or slug_safe
            detail = f"- `{pattern_key}` — {summary} ({stats})"
            sample_prs = [s for p in pat.sample_prs if (s := _sanitize_markdown_inline(p))]
            if sample_prs:
                detail += f" | PRs: {', '.join(sample_prs)}"
            rationales = [s for r in pat.rationales if (s := _sanitize_markdown_inline(r))]
            if rationales:
                detail += f" | Rationales: {'; '.join(rationales)}"
            lines.append(detail)

    lines.extend(
        [
            "",
            "### P0 False-Positive Calibration",
            "",
            "_P0 defects are never suppressed; verify these upstream guards during Pass 2 falsification._",
            "",
        ]
    )

    if not memory.false_positive_calibration:
        lines.append("- _No P0 calibration notes recorded._")
    else:
        for entry in memory.false_positive_calibration:
            pr_id = _sanitize_markdown_inline(entry.get("pr_id", ""))
            finding_id = _sanitize_markdown_inline(entry.get("finding_id", ""))
            pattern_key = _sanitize_markdown_inline(entry.get("pattern_key", ""))
            summary = _sanitize_markdown_inline(entry.get("summary", ""))
            rationale = _sanitize_markdown_inline(entry.get("rationale", ""))
            parts = [f"- `{pattern_key}`" if pattern_key else "- `P0`"]
            if pr_id or finding_id:
                parts.append(f"({pr_id}:{finding_id})")
            if summary:
                parts.append(f"— {summary}")
            if rationale:
                parts.append(f"| Guard/Rationale: {rationale}")
            lines.append(" ".join(parts))

    lines.append(AUTO_RULES_END)
    return "\n".join(lines)


_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


def _find_auto_rules_span(content: str) -> tuple[int, int] | None:
    """Locate a standalone paired auto-rules marker span outside fenced code blocks."""
    in_fence_char = ""
    in_fence_len = 0
    latest_start: int | None = None
    offset = 0

    for line in content.splitlines(keepends=True):
        nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[:-len(nl)] if nl else line

        if in_fence_char:
            stripped = body.lstrip(" ")
            indent = len(body) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(in_fence_char * in_fence_len)
                and stripped.rstrip(" \t").strip(in_fence_char) == ""
            ):
                in_fence_char = ""
                in_fence_len = 0
            offset += len(line)
            continue

        fence_match = _FENCE_OPEN_RE.match(body)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2)
            if marker[0] != "`" or "`" not in info:
                in_fence_char = marker[0]
                in_fence_len = len(marker)
                offset += len(line)
                continue

        trimmed = body.strip()
        if trimmed == AUTO_RULES_START:
            latest_start = offset + body.index(AUTO_RULES_START)
        elif trimmed == AUTO_RULES_END and latest_start is not None:
            end_idx = offset + body.index(AUTO_RULES_END) + len(AUTO_RULES_END)
            return latest_start, end_idx

        offset += len(line)

    return None


def sync_auto_rules_md(rules_path: str, memory: NoiseMemory) -> str:
    """Update only the auto-managed block in ``rules_path`` without altering human rules."""
    target = Path(rules_path)
    block = _build_auto_rules_block(memory)

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        new_content = block + "\n"
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_content)
        return new_content

    with open(target, "r", encoding="utf-8", newline="") as fh:
        existing = fh.read()

    span = _find_auto_rules_span(existing)
    if span is not None:
        start_idx, end_idx = span
        new_content = existing[:start_idx] + block + existing[end_idx:]
    elif not existing:
        new_content = block + "\n"
    elif existing.endswith("\n\n") or existing.endswith("\r\n\r\n"):
        new_content = existing + block + "\n"
    elif existing.endswith("\n") or existing.endswith("\r\n"):
        new_content = existing + "\n" + block + "\n"
    else:
        new_content = existing + "\n\n" + block + "\n"

    with open(target, "w", encoding="utf-8", newline="") as fh:
        fh.write(new_content)
    return new_content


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
