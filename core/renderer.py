"""Structured Markdown review renderer with SCM capability degradation."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from core.fingerprints import OUTSIDE_DIFF_TAG, encode_finding_tag, encode_state_tag
from core.models import (
    InlineComment,
    PRInfo,
    SCMCapabilities,
    ScoreResult,
    TrackedFinding,
)
from core.scoring import is_blocking_finding
from core.state import OPEN_STATUSES

_SEVERITY_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}
_SEVERITY_BADGES: dict[str, str] = {
    "P0": "**[P0]**",
    "P1": "**[P1]**",
    "P2": "**[P2]**",
}
_IMPACT_LABELS: dict[str, str] = {
    "LOW": "低影响",
    "MEDIUM": "中影响",
    "HIGH": "高影响",
    "CRITICAL": "极高影响",
}
_BUILTIN_VERDICT_ZH: dict[str, str] = {
    "Critical problems — major rethink needed": "存在严重问题，建议重新设计。",
    "Significant bugs — needs rework": "存在明显缺陷，需修改后再合入。",
    "Implementation issues — address feedback first": "存在实现问题，请先处理阻塞意见。",
    "Minor polish needed — small fixes recommended": "存在细节问题，建议修复后再合入。",
    "Production ready — merge allowed": "可安全合入。",
}
_BACKTICK_RUN_RE = re.compile(r"`+")
_CSR_HTML_TAG_OPEN_RE = re.compile(r"<!--(\s*csr:)", re.IGNORECASE)
_ROUTINE_WARNING_PREFIXES: tuple[str, ...] = ("Oversized hunk in ",)


def _neutralize_csr_tags(text: str) -> str:
    """Prevent untrusted prose from forging CSR HTML metadata comments."""
    return _CSR_HTML_TAG_OPEN_RE.sub(r"&lt;!--\1", text)


def _inline_code(text: str) -> str:
    """Wrap ``text`` in a backtick-safe CommonMark inline code span."""
    runs = [len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(text)]
    delim = "`" * ((max(runs) + 1) if runs else 1)
    if text.startswith("`") or text.endswith("`") or (text.startswith(" ") and text.endswith(" ") and text.strip()):
        return f"{delim} {text} {delim}"
    return f"{delim}{text}{delim}"


def _normalize_line_bounds(start_line: int, end_line: int) -> tuple[int, int]:
    if start_line > 0 and end_line > 0 and end_line < start_line:
        return end_line, start_line
    return start_line, end_line


def _severity_rank(severity: str) -> int:
    return _SEVERITY_ORDER.get(severity.strip().upper(), 99)


def _severity_badge(severity: str) -> str:
    sev = severity.strip().upper()
    return _SEVERITY_BADGES.get(sev, f"**[{sev or 'P2'}]**")


def _sort_findings(findings: list[TrackedFinding]) -> list[TrackedFinding]:
    return sorted(
        findings,
        key=lambda f: (
            _severity_rank(f.severity),
            f.file,
            f.start_line,
            f.end_line,
            f.id,
        ),
    )


def _is_open(finding: TrackedFinding) -> bool:
    return finding.status.strip().lower() in OPEN_STATUSES


def _validate_strictness(strictness: int) -> int:
    if isinstance(strictness, bool) or not isinstance(strictness, int) or strictness not in (1, 2, 3):
        raise ValueError(f"Expected strictness to be 1, 2, or 3, got {strictness!r}")
    return strictness


def _is_inline_candidate(finding: TrackedFinding, strictness: int) -> bool:
    """Return True if a finding should be rendered as an inline comment."""
    if not _is_open(finding) or finding.diff_scope.strip().lower() != "in_diff":
        return False
    return not (strictness >= 3 and finding.severity.strip().upper() == "P2")


def _filter_surface_warnings(warnings: list[str] | None) -> list[str]:
    """Drop empty and routine slicer chunking warnings; neutralize CSR tags."""
    filtered: list[str] = []
    for raw in warnings or []:
        if not raw:
            continue
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith(_ROUTINE_WARNING_PREFIXES):
            continue
        filtered.append(_neutralize_csr_tags(cleaned))
    return filtered


def _safe_comment_url(url: str | None) -> str | None:
    """Validate and escape a comment URL for safe CommonMark link rendering."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    escaped = (
        cleaned.replace("(", "%28")
        .replace(")", "%29")
        .replace(" ", "%20")
        .replace("<", "%3C")
        .replace(">", "%3E")
    )
    return escaped


def _safe_tag_token(value: str, fallback: str) -> str:
    cleaned = re.sub(r"\s+", "-", value.strip())
    while "-->" in cleaned:
        cleaned = cleaned.replace("-->", "")
    return cleaned or fallback


def _normalize_round_history(
    round_history: dict[int | str, str] | None,
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_rnd, raw_sha in (round_history or {}).items():
        if isinstance(raw_rnd, bool):
            continue
        sha_clean = str(raw_sha).strip()
        if not sha_clean:
            continue
        try:
            rnd_int = int(raw_rnd)
        except (TypeError, ValueError):
            continue
        if rnd_int >= 0:
            normalized[str(rnd_int)] = sha_clean
    return normalized


def _finding_tag_for(
    finding: TrackedFinding,
    round_num: int,
    *,
    commit_sha: str | None = None,
    round_history: dict[str, str] | None = None,
    include_detail: bool = False,
) -> str:
    tag_round = finding.round_introduced if finding.round_introduced > 0 else round_num
    tag_commit: str | None = None
    if round_history and str(tag_round) in round_history:
        tag_commit = round_history[str(tag_round)]
    elif tag_round == round_num and commit_sha and commit_sha.strip():
        tag_commit = commit_sha.strip()
    if tag_commit:
        tag_commit = _safe_tag_token(tag_commit, "") or None
    start_line, end_line = _normalize_line_bounds(finding.start_line, finding.end_line)
    related_payload = (
        [
            {"file": loc.file, "start_line": loc.start_line, "end_line": loc.end_line}
            for loc in finding.related_locations
        ]
        if finding.related_locations
        else None
    )
    return encode_finding_tag(
        finding_id=finding.id,
        fp=finding.fp,
        severity=_safe_tag_token(finding.severity, "P2"),
        category=_safe_tag_token(finding.category, "general"),
        scope=_safe_tag_token(finding.diff_scope, "in_diff"),
        round_num=tag_round,
        commit=tag_commit,
        file_path=finding.file,
        start_line=start_line,
        end_line=end_line,
        title=finding.title if include_detail else None,
        claim=finding.claim if include_detail else None,
        suggested_fix=finding.suggested_fix if include_detail else None,
        suggested_fix_code=finding.suggested_fix_code if include_detail else None,
        related_locations=related_payload,
    )


def _fence_code_block(code: str, lang: str = "") -> str:
    """Wrap ``code`` in a Markdown fence longer than any backtick run inside it."""
    cleaned = code.rstrip("\r\n")
    runs = [len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(cleaned)]
    fence_len = max(3, (max(runs) + 1) if runs else 3)
    fence = "`" * fence_len
    header = f"{fence}{lang}" if lang else fence
    return f"{header}\n{cleaned}\n{fence}"


def _render_mermaid_block(mermaid_diagram: str | None) -> str | None:
    if not mermaid_diagram:
        return None
    stripped = mermaid_diagram.strip()
    if not stripped:
        return None
    if stripped.startswith("```"):
        return stripped
    return _fence_code_block(stripped, lang="mermaid")


def _format_location(finding: TrackedFinding) -> str:
    file_path = finding.file.strip()
    if not file_path:
        return "`(unknown location)`"
    start_line, end_line = _normalize_line_bounds(finding.start_line, finding.end_line)
    if start_line > 0 and end_line > start_line:
        return _inline_code(f"{file_path}:{start_line}-{end_line}")
    if start_line > 0:
        return _inline_code(f"{file_path}:{start_line}")
    return _inline_code(file_path)


def _format_line_range(finding: TrackedFinding) -> str:
    start_line, end_line = _normalize_line_bounds(finding.start_line, finding.end_line)
    if start_line > 0 and end_line > start_line:
        return f"L{start_line}-L{end_line}"
    if start_line > 0:
        return f"L{start_line}"
    return "file"


def _short_sha(sha: str) -> str:
    cleaned = sha.strip()
    return cleaned[:7] if cleaned else "unknown"


def _finding_title(finding: TrackedFinding) -> str:
    raw = finding.title.strip() or finding.category.strip() or finding.id
    return _neutralize_csr_tags(raw)


def _render_related_locations_line(finding: TrackedFinding) -> str | None:
    if not finding.related_locations:
        return None
    formatted: list[str] = []
    for loc in finding.related_locations:
        file_path = loc.file.strip()
        if not file_path:
            continue
        start_line, end_line = _normalize_line_bounds(loc.start_line, loc.end_line)
        if start_line > 0 and end_line > start_line:
            coord = f"{file_path}:{start_line}-{end_line}"
        elif start_line > 0:
            coord = f"{file_path}:{start_line}"
        else:
            coord = file_path
        formatted.append(_inline_code(_neutralize_csr_tags(coord)))
    if not formatted:
        return None
    return f"同类受影响位置：{'、'.join(formatted)}"


def _render_fix_blocks(
    finding: TrackedFinding,
    *,
    supports_suggestions: bool,
) -> list[str]:
    blocks: list[str] = []
    if finding.suggested_fix and finding.suggested_fix.strip():
        blocks.append(_neutralize_csr_tags(finding.suggested_fix.strip()))
    if finding.suggested_fix_code and finding.suggested_fix_code.strip():
        lang = "suggestion" if supports_suggestions else ""
        blocks.append(_fence_code_block(finding.suggested_fix_code, lang=lang))
    return blocks


def _localize_verdict(verdict: str) -> str:
    cleaned = verdict.strip()
    return _BUILTIN_VERDICT_ZH.get(cleaned, cleaned)


def _render_verdict_line(
    score_result: ScoreResult,
    active_open: list[TrackedFinding],
    risk_level: str | None,
    *,
    strictness: int = 2,
) -> str:
    if score_result.score == 5:
        if not active_open:
            verdict = "可安全合入，未发现需处理的问题。"
        elif all(not is_blocking_finding(f, strictness=strictness) for f in active_open):
            verdict = f"可安全合入，含 {len(active_open)} 条非阻塞建议。"
        else:
            verdict = _localize_verdict(score_result.verdict)
    else:
        verdict = _localize_verdict(score_result.verdict)

    label = _IMPACT_LABELS.get((risk_level or "").strip().upper())
    return f"**[{label}]** {verdict}" if label else verdict


def _render_finding_summary_line(index: int, finding: TrackedFinding) -> str:
    badge = _severity_badge(finding.severity)
    title = f"**{_finding_title(finding)}**"
    dispute_note = (
        " *(作者对 P0 存异议)*"
        if finding.status.strip().lower() == "author_disputed_p0"
        else ""
    )
    safe_url = _safe_comment_url(finding.comment_url)
    if safe_url:
        return f"{index}. {badge} {title} [▶]({safe_url}){dispute_note}"

    scope_note = (
        " *(Diff 外)*"
        if finding.diff_scope.strip().lower() == "outside_diff"
        else ""
    )
    return (
        f"{index}. {badge} {title} · {_format_location(finding)} "
        f"({_inline_code(finding.id)}){scope_note}{dispute_note}"
    )


def _append_finding_block(
    lines: list[str],
    finding: TrackedFinding,
    header_line: str,
    round_num: int,
    *,
    commit_sha: str | None = None,
    round_history: dict[str, str] | None = None,
) -> None:
    lines.extend(["", header_line])
    if finding.claim and finding.claim.strip():
        lines.extend(["", _neutralize_csr_tags(finding.claim.strip())])
    related_line = _render_related_locations_line(finding)
    if related_line:
        lines.extend(["", related_line])
    for block in _render_fix_blocks(finding, supports_suggestions=False):
        lines.extend(["", block])
    tag = _finding_tag_for(
        finding, round_num, commit_sha=commit_sha, round_history=round_history, include_detail=True
    )
    lines.extend(["", tag])


def _dispute_suffix(finding: TrackedFinding) -> str:
    return " *(作者对 P0 存异议)*" if finding.status.strip().lower() == "author_disputed_p0" else ""


def _render_folded_in_diff_section(
    in_diff_findings: list[TrackedFinding],
    round_num: int,
    *,
    commit_sha: str | None = None,
    round_history: dict[str, str] | None = None,
) -> list[str]:
    lines: list[str] = [
        "### 行内问题",
        "",
        (
            "> 当前 SCM 平台不支持行内评论。回复 `dismiss <ID>: <reason>` 可忽略对应问题"
            f"（例如 `dismiss {in_diff_findings[0].id}: 符合预期行为`）。"
        ),
    ]
    grouped: dict[str, list[TrackedFinding]] = {}
    for finding in in_diff_findings:
        grouped.setdefault(finding.file.strip() or "(unknown file)", []).append(finding)
    ordered_files = sorted(
        grouped,
        key=lambda path: (min(_severity_rank(item.severity) for item in grouped[path]), path),
    )
    for file_path in ordered_files:
        lines.extend(["", f"#### {_inline_code(file_path)}"])
        for finding in grouped[file_path]:
            header = (
                f"{_severity_badge(finding.severity)} **{_finding_title(finding)}** "
                f"· {_inline_code(_format_line_range(finding))} ({_inline_code(finding.id)})"
                f"{_dispute_suffix(finding)}"
            )
            _append_finding_block(
                lines, finding, header, round_num, commit_sha=commit_sha, round_history=round_history
            )
    return lines


def _render_legacy_summary_findings_block(
    legacy_findings: list[TrackedFinding],
    round_num: int,
    *,
    commit_sha: str | None = None,
    round_history: dict[str, str] | None = None,
) -> list[str]:
    lines: list[str] = [
        "<details>",
        f"<summary>旧版摘要内遗留问题（{len(legacy_findings)}）</summary>",
        "",
        (
            "> 回复 `dismiss <ID>: <reason>` 可忽略对应问题"
            f"（例如 `dismiss {legacy_findings[0].id}: 符合预期行为`）。"
        ),
    ]
    for finding in legacy_findings:
        header = (
            f"{_severity_badge(finding.severity)} **{_finding_title(finding)}** "
            f"· {_format_location(finding)} ({_inline_code(finding.id)}){_dispute_suffix(finding)}"
        )
        _append_finding_block(
            lines, finding, header, round_num, commit_sha=commit_sha, round_history=round_history
        )
    lines.extend(["", "</details>"])
    return lines


def render_summary_markdown(
    pr_info: PRInfo,
    round_num: int,
    score_result: ScoreResult,
    open_findings: list[TrackedFinding],
    resolved_count: int,
    total_count: int,
    pr_summary_text: str,
    checked_slices: list[str],
    mermaid_diagram: str | None,
    capabilities: SCMCapabilities,
    warnings: list[str] | None = None,
    dismissed_ids: list[str] | None = None,
    addressed_ids: list[str] | None = None,
    round_history: dict[int | str, str] | None = None,
    all_findings: list[TrackedFinding] | None = None,
    strictness: int = 2,
    risk_level: str | None = None,
    preserve_summary_finding_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> str:
    """Render the structured top-level PR summary comment."""
    level = _validate_strictness(strictness)
    del checked_slices  # Retained in signature for caller compatibility.
    preserve_ids = set(preserve_summary_finding_ids or ())
    sorted_all = _sort_findings(open_findings)
    tag_source = _sort_findings(all_findings) if all_findings is not None else sorted_all
    active_open = [f for f in sorted_all if _is_open(f)]
    emitted_tag_ids: set[str] = set()
    merged_history = _normalize_round_history(round_history)
    if pr_info.head_sha.strip():
        merged_history[str(round_num)] = pr_info.head_sha.strip()
    resolved_dismissed_ids = (
        list(dismissed_ids)
        if dismissed_ids is not None
        else [f.id for f in tag_source if f.status.strip().lower() == "dismissed"]
    )
    resolved_addressed_ids = (
        list(addressed_ids)
        if addressed_ids is not None
        else [f.id for f in tag_source if f.status.strip().lower() == "addressed"]
    )
    sections: list[str] = [
        f"## 置信度评分：{score_result.score}/5",
        "",
        _render_verdict_line(score_result, active_open, risk_level, strictness=level),
    ]

    cleaned_warnings = _filter_surface_warnings(warnings)
    if cleaned_warnings:
        sections.extend(["", "<details>", f"<summary>注意事项（{len(cleaned_warnings)}）</summary>", ""])
        sections.extend(f"- {warning}" for warning in cleaned_warnings)
        sections.extend(["", "</details>"])

    if active_open:
        sections.extend(["", "### 问题清单", ""])
        sections.extend(_render_finding_summary_line(idx, finding) for idx, finding in enumerate(active_open, start=1))

    if not capabilities.supports_inline_comments:
        in_diff_open = [f for f in active_open if f.diff_scope.strip().lower() == "in_diff"]
        if in_diff_open:
            sections.append("")
            sections.extend(
                _render_folded_in_diff_section(
                    in_diff_open, round_num, commit_sha=pr_info.head_sha, round_history=merged_history
                )
            )
            emitted_tag_ids.update(f.id for f in in_diff_open)
    elif preserve_ids:
        legacy_open = [f for f in active_open if f.diff_scope.strip().lower() == "in_diff" and f.id in preserve_ids]
        if legacy_open:
            sections.append("")
            sections.extend(
                _render_legacy_summary_findings_block(
                    legacy_open, round_num, commit_sha=pr_info.head_sha, round_history=merged_history
                )
            )
            emitted_tag_ids.update(f.id for f in legacy_open)

    sections.extend(["", "### 变更摘要", "", _neutralize_csr_tags(pr_summary_text.strip()) or "暂无摘要。"])

    mermaid_block = _render_mermaid_block(mermaid_diagram)
    if mermaid_block:
        sections.extend(["", "### 流程图", "", _neutralize_csr_tags(mermaid_block)])

    footer_parts = [f"已检视 {round_num} 轮", f"最近提交：`{_short_sha(pr_info.head_sha)}`"]
    if total_count > 0:
        footer_parts.append(f"已解决：{resolved_count}/{total_count}")
    footer = f"<sub>{' · '.join(footer_parts)}</sub>"

    state_tag = encode_state_tag(
        round_num=round_num, commit=pr_info.head_sha, score=score_result.score,
        open_ids=[f.id for f in active_open], dismissed_ids=resolved_dismissed_ids,
        addressed_ids=resolved_addressed_ids, history=merged_history or None,
    )
    sections.extend(["", "---", footer, state_tag])

    # Preserve in_diff finding tags when inline comments are unavailable, or for
    # legacy summary-only in_diff IDs during in-flight PR upgrades.
    if not capabilities.supports_inline_comments or preserve_ids:
        for finding in tag_source:
            if finding.id in emitted_tag_ids or finding.diff_scope.strip().lower() != "in_diff":
                continue
            is_open = _is_open(finding)
            if not capabilities.supports_inline_comments:
                if is_open:
                    continue
                include_detail = False
            elif finding.id in preserve_ids:
                include_detail = is_open
            else:
                continue
            sections.append(
                _finding_tag_for(
                    finding, round_num, commit_sha=pr_info.head_sha,
                    round_history=merged_history, include_detail=include_detail,
                )
            )
            emitted_tag_ids.add(finding.id)

    return "\n".join(sections)


def render_inline_comments(
    findings: list[TrackedFinding],
    round_num: int,
    capabilities: SCMCapabilities,
    *,
    commit_sha: str | None = None,
    round_history: dict[int | str, str] | None = None,
    strictness: int = 2,
) -> list[InlineComment]:
    """Render concise severity-badged inline comments for open ``in_diff`` findings."""
    level = _validate_strictness(strictness)
    if not capabilities.supports_inline_comments:
        return []
    normalized_history = _normalize_round_history(round_history)
    in_diff_open = _sort_findings([f for f in findings if _is_inline_candidate(f, level)])

    comments: list[InlineComment] = []
    for finding in in_diff_open:
        norm_start, norm_end = _normalize_line_bounds(finding.start_line, finding.end_line)
        line = norm_end if norm_end > 0 else (norm_start if norm_start > 0 else 1)
        start_line = norm_start if norm_start > 0 and norm_end > norm_start else None

        body_parts: list[str] = [f"{_severity_badge(finding.severity)} **{_finding_title(finding)}**"]
        if finding.claim and finding.claim.strip():
            body_parts.extend(["", _neutralize_csr_tags(finding.claim.strip())])
        if finding.status.strip().lower() == "author_disputed_p0":
            body_parts.extend(["", "*作者对 P0 存异议：需非作者评审确认后方可清除。*"])
        related_line = _render_related_locations_line(finding)
        if related_line:
            body_parts.extend(["", related_line])
        for block in _render_fix_blocks(finding, supports_suggestions=capabilities.supports_suggestions):
            body_parts.extend(["", block])
        tag = _finding_tag_for(
            finding, round_num, commit_sha=commit_sha, round_history=normalized_history, include_detail=True
        )
        body_parts.extend(["", f"<sub>{_inline_code(finding.id)}</sub>", tag])
        comments.append(InlineComment(path=finding.file, line=line, start_line=start_line, body="\n".join(body_parts), side="RIGHT"))

    return comments


def render_outside_diff_markdown(
    outside_findings: list[TrackedFinding],
    round_num: int,
    *,
    commit_sha: str | None = None,
    round_history: dict[int | str, str] | None = None,
    has_existing_comment: bool = False,
) -> str | None:
    """Render the dedicated Outside-Diff comment, or ``None`` when nothing exists to show or clear."""
    active_outside = _sort_findings([f for f in outside_findings if _is_open(f)])
    closed_outside = _sort_findings([f for f in outside_findings if not _is_open(f)])
    if not active_outside and not has_existing_comment and not closed_outside:
        return None
    normalized_history = _normalize_round_history(round_history)

    if not active_outside:
        lines: list[str] = [
            "### Diff 外问题",
            "",
            "此前标记的 Diff 外问题均已解决或忽略。",
            "",
            OUTSIDE_DIFF_TAG,
        ]
        for finding in closed_outside:
            lines.append(
                _finding_tag_for(
                    finding,
                    round_num,
                    commit_sha=commit_sha,
                    round_history=normalized_history,
                )
            )
        return "\n".join(lines)

    lines = [
        "### Diff 外问题",
        "",
        (
            "> 本次修改范围外的问题（`P0`/`P1` 影响评分，`P2` 仅作参考）。"
            "回复 `dismiss <ID>: <reason>` 可忽略"
            f"（例如 `dismiss {active_outside[0].id}: 已由网关层处理`）。"
        ),
    ]

    for finding in active_outside:
        advisory_note = " *(参考)*" if finding.severity.strip().upper() == "P2" else ""
        header = (
            f"{_severity_badge(finding.severity)} **{_finding_title(finding)}** "
            f"· {_format_location(finding)} ({_inline_code(finding.id)}){advisory_note}{_dispute_suffix(finding)}"
        )
        _append_finding_block(
            lines, finding, header, round_num, commit_sha=commit_sha, round_history=normalized_history
        )

    lines.extend(["", OUTSIDE_DIFF_TAG])
    for finding in closed_outside:
        lines.append(
            _finding_tag_for(finding, round_num, commit_sha=commit_sha, round_history=normalized_history)
        )
    return "\n".join(lines)
