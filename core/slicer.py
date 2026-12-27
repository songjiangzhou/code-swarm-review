"""Deterministic graph-aware unified diff slicer with hard size bounds."""

from __future__ import annotations

import fnmatch
import math
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any

from core.models import DiffHunk, FileDiff, Slice, SliceManifest
from core.slicing_graph import (
    build_clustering_adjacency,
    merge_graph_edges,
    normalize_posix_path,
    partition_large_component,
)

_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"
)
_BINARY_FILES_RE = re.compile(r"^Binary files .+ differ$")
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


@dataclass
class _DiffUnit:
    file_path: str
    old_path: str | None
    is_rename: bool
    hunks: list[dict[str, Any]]
    diff_lines: int
    oversized_hunk: bool = False
    unit_index: int = 0


@dataclass
class _AnnotatedLine:
    text: str
    old_no: int
    new_no: int
    old_delta: int
    new_delta: int
    is_diff: bool


_normalize_path = normalize_posix_path


def _split_diff_lines(diff_text: str) -> list[str]:
    """Split diff text strictly on LF/CRLF, preserving Unicode/control separators inside lines."""
    if not diff_text:
        return []
    lines = diff_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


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
            if (
                i + 3 < len(inner)
                and all(c in "01234567" for c in inner[i + 1 : i + 4])
            ):
                out.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _read_git_token(text: str, start: int) -> tuple[str, int]:
    """Read one possibly C-quoted token from a ``diff --git`` header."""
    i = start
    while i < len(text) and text[i] == " ":
        i += 1
    if i >= len(text):
        return "", i
    if text[i] == '"':
        j = i + 1
        while j < len(text):
            if text[j] == "\\" and j + 1 < len(text):
                j += 2
                continue
            if text[j] == '"':
                j += 1
                break
            j += 1
        return _unquote_git_path(text[i:j]), j
    j = text.find(" ", i)
    if j == -1:
        return text[i:], len(text)
    return text[i:j], j


def _strip_diff_prefix(path: str, prefix: str) -> str:
    if path.startswith(prefix):
        return path[len(prefix) :]
    return path


def _parse_diff_git_header(line: str) -> tuple[str, str]:
    """Extract ``(old_path, new_path)`` from a ``diff --git ...`` line."""
    rest = line[len("diff --git ") :]
    if rest.startswith('"'):
        tok1, pos = _read_git_token(rest, 0)
        rem = rest[pos:].lstrip(" ")
        tok2 = _unquote_git_path(rem)
        return (
            _normalize_path(_strip_diff_prefix(tok1, "a/")),
            _normalize_path(_strip_diff_prefix(tok2, "b/")),
        )

    if rest.endswith('"'):
        sep = rest.find(' "')
        if sep != -1:
            tok1 = rest[:sep]
            tok2 = _unquote_git_path(rest[sep + 1 :])
            return (
                _normalize_path(_strip_diff_prefix(tok1, "a/")),
                _normalize_path(_strip_diff_prefix(tok2, "b/")),
            )

    match = _EQUAL_DIFF_PATHS_RE.match(rest)
    if match:
        same = _normalize_path(match.group(1))
        return same, same

    if rest.startswith("a/"):
        sep = rest.find(" b/", 2)
        if sep != -1:
            return (
                _normalize_path(rest[2:sep]),
                _normalize_path(rest[sep + 3 :]),
            )

    tok1, pos = _read_git_token(rest, 0)
    rem = rest[pos:].lstrip(" ")
    tok2 = _unquote_git_path(rem) if rem else ""
    return (
        _normalize_path(_strip_diff_prefix(tok1, "a/")),
        _normalize_path(_strip_diff_prefix(tok2, "b/")),
    )


def _parse_header_path(raw: str, prefix: str) -> str | None:
    """Parse ``---`` or ``+++`` target path, returning None for ``/dev/null``."""
    token = raw.split("\t", 1)[0]
    unquoted = _unquote_git_path(token)
    if unquoted == "/dev/null":
        return None
    return _normalize_path(_strip_diff_prefix(unquoted, prefix))


def parse_unified_diff(diff_text: str) -> list[FileDiff]:
    """Parse a unified diff into ``FileDiff`` records.

    Handles normal edits, newly added files (``--- /dev/null``), deleted files
    (``+++ /dev/null``), renames (including rename-only with 0 hunks), binary
    files (``Binary files ... differ`` / ``GIT binary patch``), quoted paths,
    CRLF line endings, and hunk headers with omitted counts.
    """
    if not diff_text or not diff_text.strip():
        return []

    results: list[FileDiff] = []

    current_path: str | None = None
    current_old_path: str | None = None
    rename_from: str | None = None
    rename_to: str | None = None
    is_binary = False
    is_rename = False
    saw_plus_header = False
    hunks: list[DiffHunk] = []

    hunk_meta: tuple[int, int, int, int, str] | None = None
    hunk_lines: list[str] = []
    hunk_diff_lines = 0
    old_remaining = 0
    new_remaining = 0

    def finalize_hunk() -> None:
        nonlocal hunk_meta, hunk_lines, hunk_diff_lines, old_remaining, new_remaining
        if hunk_meta is None:
            return
        old_start, old_count, new_start, new_count, header = hunk_meta
        hunks.append(
            DiffHunk(
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=header,
                lines=hunk_lines,
                diff_lines=hunk_diff_lines,
            )
        )
        hunk_meta = None
        hunk_lines = []
        hunk_diff_lines = 0
        old_remaining = 0
        new_remaining = 0

    def finalize_file() -> None:
        nonlocal current_path, current_old_path, rename_from, rename_to
        nonlocal is_binary, is_rename, saw_plus_header, hunks
        finalize_hunk()
        final_path = rename_to or current_path or current_old_path or ""
        if not final_path:
            current_path = None
            current_old_path = None
            rename_from = None
            rename_to = None
            is_binary = False
            is_rename = False
            saw_plus_header = False
            hunks = []
            return
        final_old = (rename_from or current_old_path) if is_rename else None
        final_hunks = [] if is_binary else hunks
        total_lines = 0 if is_binary else sum(h.diff_lines for h in final_hunks)
        results.append(
            FileDiff(
                path=final_path,
                old_path=final_old,
                is_binary=is_binary,
                is_rename=is_rename,
                hunks=final_hunks,
                diff_lines=total_lines,
            )
        )
        current_path = None
        current_old_path = None
        rename_from = None
        rename_to = None
        is_binary = False
        is_rename = False
        saw_plus_header = False
        hunks = []

    for line in _split_diff_lines(diff_text):
        # While inside a hunk whose declared line counts are not yet exhausted,
        # treat +/-/space lines strictly as hunk body (never as file headers).
        if hunk_meta is not None and (old_remaining > 0 or new_remaining > 0):
            if line.startswith("\\"):
                hunk_lines.append(line)
                continue
            if line.startswith("+"):
                hunk_lines.append(line)
                hunk_diff_lines += 1
                new_remaining -= 1
                continue
            if line.startswith("-"):
                hunk_lines.append(line)
                hunk_diff_lines += 1
                old_remaining -= 1
                continue
            if line.startswith(" ") or line == "":
                hunk_lines.append(line)
                old_remaining -= 1
                new_remaining -= 1
                continue
            finalize_hunk()

        if line.startswith("diff --git "):
            finalize_file()
            old_p, new_p = _parse_diff_git_header(line)
            current_old_path = old_p
            current_path = new_p
            continue

        if current_path is None and line.startswith("--- "):
            parsed_old = _parse_header_path(line[4:], "a/")
            current_old_path = parsed_old
            current_path = parsed_old if parsed_old is not None else ""
            continue

        if current_path is None:
            continue

        if is_binary:
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            finalize_hunk()
            old_start = int(hunk_match.group(1))
            old_count = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            new_start = int(hunk_match.group(3))
            new_count = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            hunk_meta = (old_start, old_count, new_start, new_count, line)
            hunk_lines = []
            hunk_diff_lines = 0
            old_remaining = old_count
            new_remaining = new_count
            continue

        if hunk_meta is not None:
            if (
                line.startswith(("--- ", "+++ "))
                or line == "GIT binary patch"
                or _BINARY_FILES_RE.match(line)
            ):
                finalize_hunk()
            elif line.startswith("\\"):
                hunk_lines.append(line)
                continue
            elif line.startswith(("+", "-")):
                hunk_lines.append(line)
                hunk_diff_lines += 1
                continue
            elif line.startswith(" "):
                hunk_lines.append(line)
                continue
            else:
                finalize_hunk()

        if line.startswith("rename from "):
            is_rename = True
            rename_from = _normalize_path(_unquote_git_path(line[len("rename from ") :]))
            continue

        if line.startswith("rename to "):
            is_rename = True
            rename_to = _normalize_path(_unquote_git_path(line[len("rename to ") :]))
            current_path = rename_to
            continue

        if line.startswith("copy from "):
            current_old_path = _normalize_path(_unquote_git_path(line[len("copy from ") :]))
            continue

        if line.startswith("copy to "):
            current_path = _normalize_path(_unquote_git_path(line[len("copy to ") :]))
            continue

        if line == "GIT binary patch" or _BINARY_FILES_RE.match(line):
            is_binary = True
            finalize_hunk()
            continue

        if line.startswith("--- "):
            parsed_old = _parse_header_path(line[4:], "a/")
            if hunks or saw_plus_header:
                finalize_file()
                current_old_path = parsed_old
                current_path = parsed_old if parsed_old is not None else ""
                continue
            if parsed_old is not None:
                current_old_path = parsed_old
            continue

        if line.startswith("+++ "):
            parsed_new = _parse_header_path(line[4:], "b/")
            if parsed_new is not None:
                current_path = parsed_new
            elif current_old_path is not None:
                current_path = current_old_path
            saw_plus_header = True
            continue

    finalize_file()
    return results


def _escape_char_class_chunk(chunk: str) -> str:
    """Escape characters inside a regex character class so Python re never warns or misparses."""
    out: list[str] = []
    for ch in chunk:
        if ch in "\\[]-&~|^":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _translate_glob_bracket(stuff: str) -> str:
    """Translate a POSIX glob bracket expression body into a path-safe regex fragment."""
    negated = stuff.startswith("!")
    body = stuff[1:] if negated else stuff
    if not body:
        return "[^/]" if negated else "(?!)"

    if "-" not in body:
        escaped = _escape_char_class_chunk(body)
    else:
        chunks: list[str] = []
        i = 0
        end = len(body)
        k = 1
        while True:
            k = body.find("-", k, end)
            if k < 0:
                break
            chunks.append(body[i:k])
            i = k + 1
            k = k + 3
        tail = body[i:end]
        if tail:
            chunks.append(tail)
        else:
            chunks[-1] += "-"
        # Drop reversed/empty ranges (e.g. z-a) just like POSIX fnmatch.
        for idx in range(len(chunks) - 1, 0, -1):
            if chunks[idx - 1][-1] > chunks[idx][0]:
                chunks[idx - 1] = chunks[idx - 1][:-1] + chunks[idx][1:]
                del chunks[idx]
        escaped = "-".join(_escape_char_class_chunk(c) for c in chunks)

    if not escaped:
        return "[^/]" if negated else "(?!)"
    if negated:
        return f"[^/{escaped}]"
    return f"(?!/)[{escaped}]"


@lru_cache(maxsize=256)
def _compile_path_glob(pattern: str) -> re.Pattern[str]:
    """Translate a POSIX glob containing ``/`` into an anchored regex."""
    parts: list[str] = ["\\A"]
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            parts.append("(?:.+/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == n:
            parts.append("/.+")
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
    parts.append("\\Z")
    return re.compile("".join(parts))


def _matches_ignore_pattern(path: str, pattern: str) -> bool:
    """Return True if ``path`` matches POSIX glob ``pattern``."""
    norm_path = _normalize_path(path)
    raw_pat = pattern.strip()
    root_anchored = raw_pat.startswith("/") or raw_pat.startswith("./")
    norm_pat = _normalize_path(raw_pat)
    if not norm_pat:
        return False
    if norm_pat.endswith("/"):
        norm_pat = f"{norm_pat}**"
    if "/" not in norm_pat and not root_anchored:
        return fnmatch.fnmatchcase(PurePosixPath(norm_path).name, norm_pat)
    return _compile_path_glob(norm_pat).match(norm_path) is not None


def _is_ignored(path: str, ignore_patterns: list[str]) -> bool:
    return any(_matches_ignore_pattern(path, pat) for pat in ignore_patterns)


def _hunk_to_dict(
    file_path: str,
    old_path: str | None,
    is_rename: bool,
    old_start: int,
    old_count: int,
    new_start: int,
    new_count: int,
    header: str,
    lines: list[str],
    diff_lines: int,
    oversized_hunk: bool = False,
    split_note: str | None = None,
    chunk_index: int | None = None,
    chunk_count: int | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "file": file_path,
        "old_start": old_start,
        "old_count": old_count,
        "new_start": new_start,
        "new_count": new_count,
        "header": header,
        "lines": lines,
        "diff_lines": diff_lines,
        "oversized_hunk": oversized_hunk,
    }
    if is_rename and old_path is not None:
        record["is_rename"] = True
        record["old_path"] = old_path
    if split_note is not None:
        record["split_note"] = split_note
    if chunk_index is not None and chunk_count is not None:
        record["chunk_index"] = chunk_index
        record["chunk_count"] = chunk_count
    return record


def _annotate_hunk_lines(hunk: DiffHunk) -> list[_AnnotatedLine]:
    annotated: list[_AnnotatedLine] = []
    old_no = hunk.old_start
    new_no = hunk.new_start
    for text in hunk.lines:
        if text.startswith("\\"):
            annotated.append(_AnnotatedLine(text, old_no, new_no, 0, 0, False))
        elif text.startswith("+"):
            annotated.append(_AnnotatedLine(text, old_no, new_no, 0, 1, True))
            new_no += 1
        elif text.startswith("-"):
            annotated.append(_AnnotatedLine(text, old_no, new_no, 1, 0, True))
            old_no += 1
        else:
            annotated.append(_AnnotatedLine(text, old_no, new_no, 1, 1, False))
            old_no += 1
            new_no += 1
    return annotated


def _extract_outline_starts(
    file_path: str,
    file_outlines: dict[str, list[dict[str, Any]]] | None,
    hunk: DiffHunk,
) -> list[int]:
    if not file_outlines:
        return []
    entries = file_outlines.get(file_path)
    if entries is None:
        norm_target = _normalize_path(file_path)
        for key, value in file_outlines.items():
            if _normalize_path(key) == norm_target:
                entries = value
                break
    if not entries:
        return []

    lower = hunk.new_start
    upper = hunk.new_start + max(hunk.new_count, 1)
    starts: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_line = entry.get("start_line")
        if raw_line is None:
            raw_line = entry.get("line")
        if isinstance(raw_line, int) and not isinstance(raw_line, bool) and lower < raw_line < upper:
            starts.add(raw_line)
    return sorted(starts)


def _segment_by_outlines(
    annotated: list[_AnnotatedLine],
    boundaries: list[int],
) -> list[list[_AnnotatedLine]]:
    if not boundaries:
        return [annotated] if annotated else []

    boundary_idx = 0
    segments: list[list[_AnnotatedLine]] = []
    current: list[_AnnotatedLine] = []

    for item in annotated:
        # Keep trailing "\ No newline at end of file" with its preceding line.
        if item.text.startswith("\\"):
            current.append(item)
            continue
        if (
            current
            and item.new_delta > 0
            and boundary_idx < len(boundaries)
            and item.new_no >= boundaries[boundary_idx]
        ):
            segments.append(current)
            current = []
            while (
                boundary_idx < len(boundaries)
                and item.new_no >= boundaries[boundary_idx]
            ):
                boundary_idx += 1
        current.append(item)

    if current:
        segments.append(current)

    # Merge any zero-diff-line segments into an adjacent segment so chunks stay meaningful.
    merged: list[list[_AnnotatedLine]] = []
    pending_ctx: list[_AnnotatedLine] = []
    for seg in segments:
        if not any(item.is_diff for item in seg):
            if merged:
                merged[-1].extend(seg)
            else:
                pending_ctx.extend(seg)
            continue
        if pending_ctx:
            merged.append(pending_ctx + seg)
            pending_ctx = []
        else:
            merged.append(seg)
    if pending_ctx:
        if merged:
            merged[-1].extend(pending_ctx)
        else:
            merged.append(pending_ctx)
    return merged


def _split_lines_fixed(
    annotated: list[_AnnotatedLine],
    max_lines: int,
) -> list[list[_AnnotatedLine]]:
    chunks: list[list[_AnnotatedLine]] = []
    current: list[_AnnotatedLine] = []
    current_diff = 0

    for item in annotated:
        if item.is_diff and current_diff >= max_lines:
            chunks.append(current)
            current = []
            current_diff = 0
        current.append(item)
        if item.is_diff:
            current_diff += 1

    if current:
        if chunks and current_diff == 0:
            chunks[-1].extend(current)
        else:
            chunks.append(current)
    return chunks


def _split_oversized_hunk(
    file_diff: FileDiff,
    hunk: DiffHunk,
    file_outlines: dict[str, list[dict[str, Any]]] | None,
    max_lines: int,
) -> tuple[list[dict[str, Any]], str]:
    annotated = _annotate_hunk_lines(hunk)
    boundaries = _extract_outline_starts(file_diff.path, file_outlines, hunk)
    segments = _segment_by_outlines(annotated, boundaries)

    raw_chunks: list[list[_AnnotatedLine]] = []
    current: list[_AnnotatedLine] = []
    current_diff = 0

    for seg in segments:
        seg_diff = sum(1 for item in seg if item.is_diff)
        if seg_diff <= max_lines:
            if current and current_diff + seg_diff > max_lines:
                raw_chunks.append(current)
                current = []
                current_diff = 0
            current.extend(seg)
            current_diff += seg_diff
        else:
            if current:
                raw_chunks.append(current)
                current = []
                current_diff = 0
            raw_chunks.extend(_split_lines_fixed(seg, max_lines))

    if current:
        raw_chunks.append(current)

    header_match = _HUNK_HEADER_RE.match(hunk.header)
    header_suffix = header_match.group(5) if header_match else ""
    chunk_count = len(raw_chunks)
    result: list[dict[str, Any]] = []

    for idx, chunk in enumerate(raw_chunks, start=1):
        old_start = chunk[0].old_no
        new_start = chunk[0].new_no
        old_count = sum(item.old_delta for item in chunk)
        new_count = sum(item.new_delta for item in chunk)
        diff_lines = sum(1 for item in chunk if item.is_diff)
        chunk_header = f"@@ -{old_start},{old_count} +{new_start},{new_count} @@{header_suffix}"
        split_note = (
            f"Split chunk {idx}/{chunk_count} from oversized hunk {hunk.header}"
        )
        result.append(
            _hunk_to_dict(
                file_path=file_diff.path,
                old_path=file_diff.old_path,
                is_rename=file_diff.is_rename,
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=chunk_header,
                lines=[item.text for item in chunk],
                diff_lines=diff_lines,
                oversized_hunk=True,
                split_note=split_note,
                chunk_index=idx,
                chunk_count=chunk_count,
            )
        )

    split_mode = "outline boundaries" if boundaries else "line boundaries"
    warning = (
        f"Oversized hunk in '{file_diff.path}' ({hunk.diff_lines} diff lines) "
        f"was split into {chunk_count} chunks along {split_mode}."
    )
    return result, warning


def _split_file_diff(
    file_diff: FileDiff,
    file_outlines: dict[str, list[dict[str, Any]]] | None,
    max_lines: int,
    warnings: list[str],
) -> list[_DiffUnit]:
    if not file_diff.hunks or file_diff.diff_lines == 0:
        return []

    if file_diff.diff_lines <= max_lines:
        return [
            _DiffUnit(
                file_path=file_diff.path,
                old_path=file_diff.old_path,
                is_rename=file_diff.is_rename,
                hunks=[
                    _hunk_to_dict(
                        file_path=file_diff.path,
                        old_path=file_diff.old_path,
                        is_rename=file_diff.is_rename,
                        old_start=h.old_start,
                        old_count=h.old_count,
                        new_start=h.new_start,
                        new_count=h.new_count,
                        header=h.header,
                        lines=list(h.lines),
                        diff_lines=h.diff_lines,
                        oversized_hunk=False,
                    )
                    for h in file_diff.hunks
                    if h.diff_lines > 0
                ],
                diff_lines=file_diff.diff_lines,
                oversized_hunk=False,
                unit_index=0,
            )
        ]

    units: list[_DiffUnit] = []
    current_hunks: list[dict[str, Any]] = []
    current_lines = 0

    def flush() -> None:
        nonlocal current_hunks, current_lines
        if not current_hunks:
            return
        units.append(
            _DiffUnit(
                file_path=file_diff.path,
                old_path=file_diff.old_path,
                is_rename=file_diff.is_rename,
                hunks=current_hunks,
                diff_lines=current_lines,
                oversized_hunk=False,
                unit_index=len(units),
            )
        )
        current_hunks = []
        current_lines = 0

    for hunk in file_diff.hunks:
        if hunk.diff_lines == 0:
            continue
        if hunk.diff_lines > max_lines:
            flush()
            chunks, warning = _split_oversized_hunk(
                file_diff, hunk, file_outlines, max_lines
            )
            warnings.append(warning)
            for chunk in chunks:
                units.append(
                    _DiffUnit(
                        file_path=file_diff.path,
                        old_path=file_diff.old_path,
                        is_rename=file_diff.is_rename,
                        hunks=[chunk],
                        diff_lines=chunk["diff_lines"],
                        oversized_hunk=True,
                        unit_index=len(units),
                    )
                )
            continue

        if current_hunks and current_lines + hunk.diff_lines > max_lines:
            flush()

        current_hunks.append(
            _hunk_to_dict(
                file_path=file_diff.path,
                old_path=file_diff.old_path,
                is_rename=file_diff.is_rename,
                old_start=hunk.old_start,
                old_count=hunk.old_count,
                new_start=hunk.new_start,
                new_count=hunk.new_count,
                header=hunk.header,
                lines=list(hunk.lines),
                diff_lines=hunk.diff_lines,
                oversized_hunk=False,
            )
        )
        current_lines += hunk.diff_lines

    flush()
    return units


def _safe_weight(raw: Any) -> float:
    try:
        weight = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(weight) or weight < 0:
        return 0.0
    return weight


def _normalize_edges(graph_edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for edge in graph_edges:
        if not isinstance(edge, dict):
            continue
        src_raw = edge.get("source_file")
        dst_raw = edge.get("target_file")
        if not isinstance(src_raw, str) or not isinstance(dst_raw, str):
            continue
        src = _normalize_path(src_raw)
        dst = _normalize_path(dst_raw)
        if not src or not dst:
            continue
        entry: dict[str, Any] = {
            "source_file": src,
            "target_file": dst,
            "weight": _safe_weight(edge.get("weight", 1.0)),
            "relation": str(edge.get("relation", "")),
        }
        if edge.get("risk") is not None:
            entry["risk"] = str(edge["risk"])
        if isinstance(edge.get("risk_labels"), list):
            entry["risk_labels"] = [str(label) for label in edge["risk_labels"]]
        normalized.append(entry)
    return normalized


def _parent_dir(path: str) -> str:
    parent = PurePosixPath(path).parent.as_posix()
    return "" if parent == "." else parent


def _pack_units_for_component(
    component_units: list[_DiffUnit],
    adjacency: dict[str, dict[str, float]],
    file_weight: dict[str, float],
    max_files: int,
    max_lines: int,
) -> list[list[_DiffUnit]]:
    remaining = list(component_units)
    buckets: list[list[_DiffUnit]] = []

    while remaining:
        # Seed with the highest-coupling remaining unit (deterministic tie-break).
        remaining.sort(
            key=lambda u: (-file_weight.get(u.file_path, 0.0), u.file_path, u.unit_index)
        )
        seed = remaining.pop(0)
        bucket: list[_DiffUnit] = [seed]
        bucket_files: set[str] = {seed.file_path}
        bucket_lines = seed.diff_lines

        while True:
            best_idx: int | None = None
            best_key: tuple[float, float, str, int] | None = None
            for idx, candidate in enumerate(remaining):
                new_file_count = (
                    len(bucket_files)
                    if candidate.file_path in bucket_files
                    else len(bucket_files) + 1
                )
                if new_file_count > max_files:
                    continue
                if bucket_lines + candidate.diff_lines > max_lines:
                    continue
                coupling_to_bucket = sum(
                    adjacency.get(candidate.file_path, {}).get(member, 0.0)
                    for member in bucket_files
                )
                key = (
                    -coupling_to_bucket,
                    -file_weight.get(candidate.file_path, 0.0),
                    candidate.file_path,
                    candidate.unit_index,
                )
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
            if best_idx is None:
                break
            chosen = remaining.pop(best_idx)
            bucket.append(chosen)
            bucket_files.add(chosen.file_path)
            bucket_lines += chosen.diff_lines

        buckets.append(bucket)

    return buckets


def _pack_units_sequential(
    units: list[_DiffUnit],
    max_files: int,
    max_lines: int,
) -> list[list[_DiffUnit]]:
    buckets: list[list[_DiffUnit]] = []
    current: list[_DiffUnit] = []
    current_files: set[str] = set()
    current_lines = 0

    for unit in units:
        new_file_count = (
            len(current_files)
            if unit.file_path in current_files
            else len(current_files) + 1
        )
        if current and (
            new_file_count > max_files or current_lines + unit.diff_lines > max_lines
        ):
            buckets.append(current)
            current = []
            current_files = set()
            current_lines = 0
        current.append(unit)
        current_files.add(unit.file_path)
        current_lines += unit.diff_lines

    if current:
        buckets.append(current)
    return buckets


def _consolidate_buckets(
    buckets: list[list[_DiffUnit]],
    max_files: int,
    max_lines: int,
) -> list[list[_DiffUnit]]:
    """Merge whole slice buckets when both fit together without breaking cohesion."""
    merged: list[list[_DiffUnit]] = []
    merged_files: list[set[str]] = []
    merged_lines: list[int] = []
    merged_oversized: list[bool] = []

    for bucket in buckets:
        b_files = {u.file_path for u in bucket}
        b_lines = sum(u.diff_lines for u in bucket)
        b_oversized = any(u.oversized_hunk for u in bucket)

        placed = False
        if not b_oversized:
            for idx in range(len(merged)):
                if merged_oversized[idx]:
                    continue
                if len(merged_files[idx] | b_files) > max_files:
                    continue
                if merged_lines[idx] + b_lines > max_lines:
                    continue
                merged[idx].extend(bucket)
                merged_files[idx].update(b_files)
                merged_lines[idx] += b_lines
                placed = True
                break

        if not placed:
            merged.append(list(bucket))
            merged_files.append(b_files)
            merged_lines.append(b_lines)
            merged_oversized.append(b_oversized)

    return merged


def _build_graph_context(
    slice_files: set[str],
    normalized_edges: list[dict[str, Any]],
) -> dict[str, Any]:
    touching: list[dict[str, Any]] = []
    external_neighbors: set[str] = set()
    risk_labels: set[str] = set()
    total_weight = 0.0

    for edge in normalized_edges:
        src = edge["source_file"]
        dst = edge["target_file"]
        if src not in slice_files and dst not in slice_files:
            continue
        touching.append(edge)
        total_weight += edge["weight"]
        if src not in slice_files:
            external_neighbors.add(src)
        if dst not in slice_files:
            external_neighbors.add(dst)
        if "risk" in edge:
            risk_labels.add(edge["risk"])
        for label in edge.get("risk_labels", ()):
            risk_labels.add(label)

    touching.sort(
        key=lambda e: (-e["weight"], e["source_file"], e["target_file"], e["relation"])
    )
    return {
        "edges": touching,
        "external_neighbors": sorted(external_neighbors),
        "risk_labels": sorted(risk_labels),
        "total_weight": total_weight,
    }


def _validate_slices(
    slices: list[Slice],
    max_files: int,
    max_lines: int,
    expected_total_lines: int,
) -> None:
    actual_total = 0
    for s in slices:
        if not (1 <= len(s.files) <= max_files):
            raise ValueError(
                f"Slice '{s.slice_id}' violates file count bound: "
                f"{len(s.files)} not in [1, {max_files}]"
            )
        if not (1 <= s.diff_lines <= max_lines):
            raise ValueError(
                f"Slice '{s.slice_id}' violates line count bound: "
                f"{s.diff_lines} not in [1, {max_lines}]"
            )
        actual_total += s.diff_lines
    if actual_total != expected_total_lines:
        raise ValueError(
            f"Slice total diff lines mismatch: {actual_total} != {expected_total_lines}"
        )


def build_slices(
    diff_text: str,
    graph_edges: list[dict[str, Any]],
    file_outlines: dict[str, list[dict[str, Any]]] | None,
    ignore_patterns: list[str],
    max_files: int = 10,
    max_lines: int = 499,
    co_change_edges: list[dict[str, Any]] | None = None,
) -> SliceManifest:
    """Slice a unified diff deterministically using graph coupling and hard bounds.

    Every emitted ``Slice`` satisfies ``1 <= len(slice.files) <= max_files`` and
    ``1 <= slice.diff_lines <= max_lines`` (default ``max_lines=499``, strictly
    under 500 diff lines).
    """
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        raise ValueError(f"max_files must be an int >= 1, got {max_files!r}")
    if isinstance(max_lines, bool) or not isinstance(max_lines, int) or max_lines < 1:
        raise ValueError(f"max_lines must be an int >= 1, got {max_lines!r}")

    file_diffs = parse_unified_diff(diff_text)
    binary_files: list[str] = []
    binary_seen: set[str] = set()
    ignored_files: list[str] = []
    ignored_seen: set[str] = set()
    warnings: list[str] = []
    units: list[_DiffUnit] = []

    for fdiff in file_diffs:
        if fdiff.is_binary:
            if fdiff.path not in binary_seen:
                binary_seen.add(fdiff.path)
                binary_files.append(fdiff.path)
            continue
        if _is_ignored(fdiff.path, ignore_patterns):
            if fdiff.path not in ignored_seen:
                ignored_seen.add(fdiff.path)
                ignored_files.append(fdiff.path)
            continue
        units.extend(_split_file_diff(fdiff, file_outlines, max_lines, warnings))

    if not units:
        return SliceManifest(
            slices=[],
            ignored_files=ignored_files,
            binary_files=binary_files,
            total_diff_lines=0,
            warnings=warnings,
        )

    units_by_file: dict[str, list[_DiffUnit]] = defaultdict(list)
    for unit in units:
        units_by_file[unit.file_path].append(unit)
    reviewable_files = set(units_by_file.keys())

    rename_map = {fd.old_path: fd.path for fd in file_diffs if fd.is_rename and fd.old_path and fd.old_path != fd.path}
    merged_edges = merge_graph_edges(graph_edges, co_change_edges, co_change_rename_map=rename_map) if co_change_edges else graph_edges
    normalized_edges = [
        edge for edge in _normalize_edges(merged_edges)
        if not any(p in binary_seen or _is_ignored(p, ignore_patterns) for p in (edge["source_file"], edge["target_file"]))
    ]
    adjacency = build_clustering_adjacency(normalized_edges, reviewable_files)

    file_weight: dict[str, float] = {
        path: sum(neighbors.values()) for path, neighbors in adjacency.items()
    }

    # Connected components over reviewable files.
    visited: set[str] = set()
    coupled_components: list[tuple[float, list[str]]] = []
    uncoupled_files: list[str] = []

    for path in sorted(reviewable_files):
        if path in visited:
            continue
        queue = deque([path])
        visited.add(path)
        comp: list[str] = []
        while queue:
            node = queue.popleft()
            comp.append(node)
            for neighbor in sorted(adjacency.get(node, {})):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)
        comp.sort()
        if len(comp) >= 2:
            # Sum undirected edge weights once per pair inside the component.
            comp_weight = (
                sum(file_weight.get(node, 0.0) for node in comp) / 2.0
            )
            coupled_components.append((comp_weight, comp))
        else:
            uncoupled_files.append(comp[0])

    coupled_components.sort(key=lambda item: (-item[0], item[1]))

    buckets: list[list[_DiffUnit]] = []
    for _, comp in coupled_components:
        comp_units = [u for p in comp for u in units_by_file[p]]
        if len(comp) > max_files or sum(u.diff_lines for u in comp_units) > max_lines:
            sub_comps = partition_large_component(comp, adjacency, max_files=max_files, force=True)
        else:
            sub_comps = [comp]
        for sub_comp in sub_comps:
            sub_units = [u for p in sub_comp for u in units_by_file[p]]
            buckets.extend(
                _pack_units_for_component(
                    sub_units, adjacency, file_weight, max_files, max_lines
                )
            )

    uncoupled_by_dir: dict[str, list[_DiffUnit]] = defaultdict(list)
    for path in sorted(uncoupled_files):
        uncoupled_by_dir[_parent_dir(path)].extend(units_by_file[path])
    for parent in sorted(uncoupled_by_dir):
        dir_units = sorted(
            uncoupled_by_dir[parent],
            key=lambda u: (u.file_path, u.unit_index),
        )
        buckets.extend(_pack_units_sequential(dir_units, max_files, max_lines))

    consolidated = _consolidate_buckets(buckets, max_files, max_lines)

    slices: list[Slice] = []
    for idx, bucket in enumerate(consolidated, start=1):
        ordered_units = sorted(bucket, key=lambda u: (u.file_path, u.unit_index))
        slice_files = sorted({u.file_path for u in ordered_units})
        slice_hunks = [h for u in ordered_units for h in u.hunks]
        slice_diff_lines = sum(u.diff_lines for u in ordered_units)
        slice_oversized = any(u.oversized_hunk for u in ordered_units)
        slices.append(
            Slice(
                slice_id=f"slice-{idx:02d}",
                files=slice_files,
                diff_lines=slice_diff_lines,
                hunks=slice_hunks,
                graph_context=_build_graph_context(set(slice_files), normalized_edges),
                oversized_hunk=slice_oversized,
            )
        )

    total_diff_lines = sum(u.diff_lines for u in units)
    _validate_slices(slices, max_files, max_lines, total_diff_lines)

    return SliceManifest(
        slices=slices,
        ignored_files=ignored_files,
        binary_files=binary_files,
        total_diff_lines=total_diff_lines,
        warnings=warnings,
    )
