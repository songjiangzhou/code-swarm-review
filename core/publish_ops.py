"""Publish-phase helpers for inline diff clamping and comment URL hydration."""

from __future__ import annotations

import re
from dataclasses import replace

from core.fingerprints import parse_finding_tags
from core.models import InlineComment, TrackedFinding
from core.scm import SCMAdapter, SCMError
from core.slicer import parse_unified_diff
from core.state import OPEN_STATUSES

_SUGGESTION_FENCE_RE = re.compile(r"^(`{3,})suggestion([ \t]*)$", re.MULTILINE)


def _range_distance(orig_start: int, orig_end: int, rng: tuple[int, int]) -> int:
    if orig_end < rng[0]:
        return rng[0] - orig_end
    return orig_start - rng[1]


def extract_right_side_hunk_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Return valid RIGHT-side ``(start_line, end_line)`` ranges per file in ``diff_text``."""
    ranges: dict[str, list[tuple[int, int]]] = {}
    for fd in parse_unified_diff(diff_text):
        file_ranges: list[tuple[int, int]] = []
        for hunk in fd.hunks:
            ln = hunk.new_start
            first_right: int | None = None
            last_right: int | None = None
            for raw_line in hunk.lines:
                if raw_line.startswith("-") or raw_line.startswith("\\"):
                    continue
                if first_right is None:
                    first_right = ln
                last_right = ln
                ln += 1
            if first_right is not None and last_right is not None:
                file_ranges.append((first_right, last_right))
        ranges[fd.path] = file_ranges
    return ranges


def clamp_inline_comments_to_diff(
    comments: list[InlineComment],
    diff_ranges: dict[str, list[tuple[int, int]]],
) -> list[InlineComment]:
    """Clamp inline comment line ranges to visible RIGHT-side hunks to prevent SCM 422 errors."""
    if not diff_ranges:
        return comments

    clamped: list[InlineComment] = []
    for comment in comments:
        if comment.side != "RIGHT":
            clamped.append(comment)
            continue
        file_ranges = diff_ranges.get(comment.path)
        if not file_ranges:
            continue

        orig_start = comment.start_line if comment.start_line is not None else comment.line
        orig_end = comment.line
        if orig_end < orig_start:
            orig_start, orig_end = orig_end, orig_start

        overlapping = [
            rng for rng in file_ranges if rng[0] <= orig_end and rng[1] >= orig_start
        ]
        if overlapping:
            chosen = max(
                overlapping,
                key=lambda rng: (
                    min(orig_end, rng[1]) - max(orig_start, rng[0]),
                    -abs(orig_end - rng[1]),
                ),
            )
            new_start = max(orig_start, chosen[0])
            new_end = min(orig_end, chosen[1])
        else:
            nearest = min(
                file_ranges,
                key=lambda rng, s=orig_start, e=orig_end: _range_distance(s, e, rng),
            )
            anchor = nearest[0] if orig_end < nearest[0] else nearest[1]
            new_start = anchor
            new_end = anchor

        if new_start == orig_start and new_end == orig_end:
            clamped.append(comment)
            continue

        downgraded_body = _SUGGESTION_FENCE_RE.sub(r"\1\2", comment.body)
        clamped.append(
            replace(
                comment,
                line=new_end,
                start_line=(new_start if new_start < new_end else None),
                body=downgraded_body,
            )
        )
    return clamped


def hydrate_inline_comment_urls(
    adapter: SCMAdapter,
    pr_key: str,
    findings: list[TrackedFinding],
) -> None:
    """Best-effort hydration of inline comment permalinks for open in-diff findings."""
    missing_by_id = {
        f.id: f
        for f in findings
        if f.status.strip().lower() in OPEN_STATUSES
        and f.diff_scope.strip().lower() == "in_diff"
        and not (f.comment_url and f.comment_url.strip())
    }
    if not missing_by_id:
        return
    try:
        threads = adapter.list_review_threads(pr_key)
    except SCMError:
        return
    for thread in threads:
        for comment in thread.comments:
            url = comment.url.strip() if comment.url else ""
            if not url:
                continue
            for tag in parse_finding_tags(comment.body):
                fid = str(tag.get("id", ""))
                target = missing_by_id.pop(fid, None)
                if target is not None:
                    target.comment_url = url
            if not missing_by_id:
                return
