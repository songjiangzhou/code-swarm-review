"""Greptile-style Markdown renderer with SCM capability degradation."""

from __future__ import annotations

import re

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
    "P0": "**[P0 Critical]**",
    "P1": "**[P1 High]**",
    "P2": "**[P2 Medium]**",
}
_BACKTICK_RUN_RE = re.compile(r"`+")
_CSR_HTML_TAG_OPEN_RE = re.compile(r"<!--(\s*csr:)", re.IGNORECASE)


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


def _render_fix_blocks(
    finding: TrackedFinding,
    *,
    supports_suggestions: bool,
) -> list[str]:
    blocks: list[str] = []
    if finding.suggested_fix and finding.suggested_fix.strip():
        blocks.append(f"**Suggested fix:** {_neutralize_csr_tags(finding.suggested_fix.strip())}")
    if finding.suggested_fix_code and finding.suggested_fix_code.strip():
        lang = "suggestion" if supports_suggestions else ""
        blocks.append(_fence_code_block(finding.suggested_fix_code, lang=lang))
    return blocks


def _render_finding_summary_line(finding: TrackedFinding) -> str:
    id_ref = (
        f"[`{finding.id}`]({finding.comment_url})"
        if finding.comment_url
        else f"`{finding.id}`"
    )
    scope_note = (
        " *(outside-diff)*"
        if finding.diff_scope.strip().lower() == "outside_diff"
        else ""
    )
    dispute_note = (
        " *(author-disputed P0 — requires non-author sign-off)*"
        if finding.status.strip().lower() == "author_disputed_p0"
        else ""
    )
    return (
        f"- {_severity_badge(finding.severity)} {id_ref} ({finding.category}) "
        f"at {_format_location(finding)} — **{_finding_title(finding)}**"
        f"{scope_note}{dispute_note}"
    )


def _render_folded_in_diff_section(
    in_diff_findings: list[TrackedFinding],
    round_num: int,
    capabilities: SCMCapabilities,
    *,
    commit_sha: str | None = None,
    round_history: dict[str, str] | None = None,
) -> list[str]:
    lines: list[str] = [
        "#### Inline Findings (Grouped)",
        "",
        (
            "> Inline comments are unavailable for this SCM provider. "
            "Dismiss any finding by replying with `dismiss <ID>: <reason>` "
            f"(e.g., `dismiss {in_diff_findings[0].id}: intentional behavior`)."
        ),
    ]

    grouped: dict[str, list[TrackedFinding]] = {}
    for finding in in_diff_findings:
        key = finding.file.strip() or "(unknown file)"
        grouped.setdefault(key, []).append(finding)

    ordered_files = sorted(
        grouped,
        key=lambda path: (
            min(_severity_rank(item.severity) for item in grouped[path]),
            path,
        ),
    )

    for file_path in ordered_files:
        lines.extend(["", f"##### {_inline_code(file_path)}"])
        for finding in grouped[file_path]:
            dispute_note = (
                " *(author-disputed P0 — requires non-author sign-off)*"
                if finding.status.strip().lower() == "author_disputed_p0"
                else ""
            )
            lines.append("")
            lines.append(
                f"{_severity_badge(finding.severity)} `{finding.id}` "
                f"(`{_format_line_range(finding)}`, {_neutralize_csr_tags(finding.category)}) — "
                f"**{_finding_title(finding)}**{dispute_note}"
            )
            if finding.claim and finding.claim.strip():
                lines.append("")
                lines.append(_neutralize_csr_tags(finding.claim.strip()))
            # Top-level summary comments cannot render inline SCM suggestion widgets.
            for block in _render_fix_blocks(
                finding, supports_suggestions=False
            ):
                lines.append("")
                lines.append(block)
            lines.append("")
            lines.append(
                _finding_tag_for(
                    finding,
                    round_num,
                    commit_sha=commit_sha,
                    round_history=round_history,
                    include_detail=True,
                )
            )

    return lines


def _render_advisory_notes_section(
    advisory_open: list[TrackedFinding],
    *,
    collapsed: bool,
    include_in_diff_details: bool,
) -> list[str]:
    """Render non-blocking advisory notes, preserving claim/fix details for non-inline in_diff P2s."""
    lines: list[str] = ["", "#### Advisory Notes", ""]
    if collapsed:
        lines.extend(
            [
                "<details>",
                f"<summary>Non-blocking P2 advisory notes ({len(advisory_open)})</summary>",
                "",
            ]
        )

    has_in_diff_details = False
    for finding in advisory_open:
        lines.append(_render_finding_summary_line(finding))
        if include_in_diff_details and finding.diff_scope.strip().lower() == "in_diff":
            has_in_diff_details = True
            if finding.claim and finding.claim.strip():
                lines.append(f"  - {_neutralize_csr_tags(finding.claim.strip())}")
            for block in _render_fix_blocks(finding, supports_suggestions=False):
                lines.append("")
                lines.append(block)
                lines.append("")

    if has_in_diff_details:
        lines.append(
            "_To dismiss an advisory note, reply with `dismiss <ID>: <reason>`._"
        )

    if collapsed:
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
) -> str:
    """Render the Greptile-style top-level PR summary comment."""
    sorted_all = _sort_findings(open_findings)
    tag_source = _sort_findings(all_findings) if all_findings is not None else sorted_all
    active_open = [f for f in sorted_all if _is_open(f)]
    blocking_open = [f for f in active_open if is_blocking_finding(f, strictness=strictness)]
    advisory_open = [f for f in active_open if not is_blocking_finding(f, strictness=strictness)]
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
        f"### Confidence Score: {score_result.score}/5",
        "",
        score_result.verdict,
    ]

    cleaned_warnings = [_neutralize_csr_tags(w.strip()) for w in (warnings or []) if w and w.strip()]
    if cleaned_warnings:
        sections.extend(["", "#### Warnings", ""])
        for warning in cleaned_warnings:
            sections.append(f"- {warning}")

    if score_result.score == 5:
        sections.extend(["", "#### What we checked", ""])
        if checked_slices:
            for item in checked_slices:
                sections.append(f"- {item}")
        else:
            sections.append("- Full diff and graph context checked.")

        if advisory_open:
            sections.extend(
                _render_advisory_notes_section(
                    advisory_open,
                    collapsed=False,
                    include_in_diff_details=True,
                )
            )
    else:
        sections.extend(["", "#### Findings", ""])
        if blocking_open:
            for finding in blocking_open:
                sections.append(_render_finding_summary_line(finding))
        else:
            sections.append("- No open blocking findings.")

        if advisory_open:
            sections.extend(
                _render_advisory_notes_section(
                    advisory_open,
                    collapsed=True,
                    include_in_diff_details=capabilities.supports_inline_comments,
                )
            )

        if not capabilities.supports_inline_comments:
            in_diff_open = [
                f for f in active_open if f.diff_scope.strip().lower() == "in_diff"
            ]
            if in_diff_open:
                sections.append("")
                sections.extend(
                    _render_folded_in_diff_section(
                        in_diff_open,
                        round_num,
                        capabilities,
                        commit_sha=pr_info.head_sha,
                        round_history=merged_history,
                    )
                )
                emitted_tag_ids.update(f.id for f in in_diff_open)

    sections.extend(
        [
            "",
            "#### Summary",
            "",
            _neutralize_csr_tags(pr_summary_text.strip()) or "No summary provided.",
        ]
    )

    mermaid_block = _render_mermaid_block(mermaid_diagram)
    if mermaid_block:
        sections.extend(["", mermaid_block])

    footer = (
        f"Reviews ({round_num}) | "
        f"Last reviewed commit: {_short_sha(pr_info.head_sha)} | "
        f"Resolved: {resolved_count}/{total_count}"
    )
    state_tag = encode_state_tag(
        round_num=round_num,
        commit=pr_info.head_sha,
        score=score_result.score,
        open_ids=[f.id for f in active_open],
        dismissed_ids=resolved_dismissed_ids,
        addressed_ids=resolved_addressed_ids,
        history=merged_history or None,
    )
    sections.extend(["", "---", footer, state_tag])

    # Preserve finding tags for in_diff findings that are not posted as inline comments
    # (either because inline comments are unsupported or because advisory P2s are folded
    # into the summary at strictness >= 2), so in-place edits never erase fingerprints.
    for finding in tag_source:
        if finding.id in emitted_tag_ids:
            continue
        if finding.diff_scope.strip().lower() != "in_diff":
            continue
        needs_summary_tag = (not capabilities.supports_inline_comments and not _is_open(finding)) or (
            not is_blocking_finding(finding, strictness=strictness)
        )
        if not needs_summary_tag:
            continue
        sections.append(
            _finding_tag_for(
                finding,
                round_num,
                commit_sha=pr_info.head_sha,
                round_history=merged_history,
                include_detail=_is_open(finding),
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
    """Render severity-badged inline comments for open blocking ``in_diff`` findings."""
    if not capabilities.supports_inline_comments:
        return []
    normalized_history = _normalize_round_history(round_history)

    in_diff_open = _sort_findings(
        [
            f
            for f in findings
            if _is_open(f)
            and f.diff_scope.strip().lower() == "in_diff"
            and is_blocking_finding(f, strictness=strictness)
        ]
    )

    comments: list[InlineComment] = []
    for finding in in_diff_open:
        norm_start, norm_end = _normalize_line_bounds(finding.start_line, finding.end_line)
        line = (
            norm_end
            if norm_end > 0
            else (norm_start if norm_start > 0 else 1)
        )
        start_line = (
            norm_start
            if norm_start > 0 and norm_end > norm_start
            else None
        )

        body_parts: list[str] = [
            f"{_severity_badge(finding.severity)} `{finding.id}` — "
            f"**{_finding_title(finding)}** ({_neutralize_csr_tags(finding.category)})"
        ]
        if finding.claim and finding.claim.strip():
            body_parts.extend(["", _neutralize_csr_tags(finding.claim.strip())])
        if finding.status.strip().lower() == "author_disputed_p0":
            body_parts.extend(
                ["", "*Author-disputed P0: requires non-author reviewer sign-off.*"]
            )
        for block in _render_fix_blocks(
            finding, supports_suggestions=capabilities.supports_suggestions
        ):
            body_parts.extend(["", block])
        body_parts.extend(
            [
                "",
                _finding_tag_for(
                    finding,
                    round_num,
                    commit_sha=commit_sha,
                    round_history=normalized_history,
                    include_detail=True,
                ),
            ]
        )

        comments.append(
            InlineComment(
                path=finding.file,
                line=line,
                start_line=start_line,
                body="\n".join(body_parts),
                side="RIGHT",
            )
        )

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
            "### Outside-Diff Findings",
            "",
            "All previously flagged outside-diff findings have been resolved or dismissed.",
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
        f"### Outside-Diff Findings (Round {round_num})",
        "",
        (
            "Issues found outside the modified diff via code-graph impact analysis "
            "(`P0`/`P1` affect the confidence score; `P2` items are advisory)."
        ),
        "",
        (
            "> Dismiss any item by replying with `dismiss <ID>: <reason>` "
            f"(e.g., `dismiss {active_outside[0].id}: handled by API gateway`)."
        ),
    ]

    for finding in active_outside:
        advisory_note = (
            " *(advisory)*" if finding.severity.strip().upper() == "P2" else ""
        )
        dispute_note = (
            " *(author-disputed P0 — requires non-author sign-off)*"
            if finding.status.strip().lower() == "author_disputed_p0"
            else ""
        )
        lines.extend(
            [
                "",
                f"{_severity_badge(finding.severity)} `{finding.id}` ({_neutralize_csr_tags(finding.category)}) "
                f"at {_format_location(finding)} — **{_finding_title(finding)}**{advisory_note}{dispute_note}",
            ]
        )
        if finding.claim and finding.claim.strip():
            lines.extend(["", _neutralize_csr_tags(finding.claim.strip())])
        for block in _render_fix_blocks(finding, supports_suggestions=False):
            lines.extend(["", block])
        lines.extend(
            [
                "",
                _finding_tag_for(
                    finding,
                    round_num,
                    commit_sha=commit_sha,
                    round_history=normalized_history,
                    include_detail=True,
                ),
            ]
        )

    lines.extend(["", OUTSIDE_DIFF_TAG])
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
