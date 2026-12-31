"""Controlled UTF-8 text and atomic JSON file IO boundary (L1 infrastructure)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

DEFAULT_CONTEXT_LINES = 25
DEFAULT_MAX_LINE_CHARS = 300
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_INTENT_BYTES = 6000
_INTENT_TRUNCATION_SUFFIX = "\n...[truncated]"


def truncate_utf8_text(
    text: str,
    max_bytes: int = DEFAULT_MAX_INTENT_BYTES,
    *,
    suffix: str = _INTENT_TRUNCATION_SUFFIX,
) -> str:
    """Truncate UTF-8 text deterministically to at most ``max_bytes`` bytes."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    if max_bytes <= len(suffix_bytes):
        return suffix_bytes[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    budget = max_bytes - len(suffix_bytes)
    prefix = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{prefix}{suffix}"


def load_review_intent(
    intent_file: str | Path | None,
    *,
    pr_title: str = "",
    pr_body: str = "",
    max_bytes: int = DEFAULT_MAX_INTENT_BYTES,
) -> tuple[str, str]:
    """Load bounded PR review intent markdown and its source label."""
    if intent_file is not None:
        target = Path(intent_file)
        if not target.is_file():
            raise FileNotFoundError(f"Intent file not found: {target}")
        raw_intent = read_text_file(target).strip()
        if raw_intent:
            return truncate_utf8_text(raw_intent, max_bytes), "intent_file"

    title = pr_title.strip()
    body = pr_body.strip()
    if title and body:
        combined = f"# {title}\n\n{body}"
    elif title:
        combined = f"# {title}"
    elif body:
        combined = body
    else:
        return "", "none"
    return truncate_utf8_text(combined, max_bytes), "pr_body"


def read_text_file(path: str | Path, *, preserve_newlines: bool = False) -> str:
    """Read a UTF-8 text file, optionally preserving exact line endings."""
    target = Path(path)
    if preserve_newlines:
        with open(target, encoding="utf-8", newline="") as fh:
            return fh.read()
    return target.read_text(encoding="utf-8")


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    preserve_newlines: bool = False,
) -> None:
    """Write UTF-8 text atomically via a same-directory temporary file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if target.exists():
        existing_mode = stat.S_IMODE(target.stat().st_mode)
    else:
        current_umask = os.umask(0o022)
        os.umask(current_umask)
        existing_mode = 0o666 & ~current_umask

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
            newline="" if preserve_newlines else None,
        ) as fh:
            fh.write(content)
        os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def read_json_file(path: str | Path, *, label: str | None = None) -> Any:
    """Read and parse a UTF-8 JSON file, raising ``FileNotFoundError`` or ``ValueError``."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"JSON file not found: {target}")
    raw = read_text_file(target)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        desc = label or str(target)
        raise ValueError(f"Invalid JSON in {desc}: {exc}") from exc


def write_json_file(
    path: str | Path,
    payload: Any,
    *,
    sort_keys: bool = False,
    ensure_ascii: bool = False,
    compact: bool = False,
) -> None:
    """Serialize ``payload`` as formatted (or compact) JSON with trailing newline atomically."""
    if compact:
        serialized = (
            json.dumps(
                payload,
                separators=(",", ":"),
                sort_keys=sort_keys,
                ensure_ascii=ensure_ascii,
            )
            + "\n"
        )
    else:
        serialized = (
            json.dumps(payload, indent=2, sort_keys=sort_keys, ensure_ascii=ensure_ascii) + "\n"
        )
    atomic_write_text(path, serialized)


def write_slice_files(
    manifest_path: str | Path,
    slices: list[dict[str, Any]],
) -> tuple[Path, list[dict[str, Any]]]:
    """Write compact per-slice JSON files beside ``manifest_path`` and prune stale slice files."""
    slice_dir = Path(manifest_path).resolve().parent / "slices"
    if slice_dir.is_symlink():
        raise ValueError(f"Refusing to write slices into symlink directory: {slice_dir}")
    if slice_dir.exists() and not slice_dir.is_dir():
        raise ValueError(f"Expected directory for slice output, got non-directory: {slice_dir}")

    validated: list[tuple[str, dict[str, Any]]] = []
    for slc in slices:
        slice_id = str(slc.get("slice_id", "")).strip()
        if (
            not slice_id
            or slice_id.startswith(".")
            or "/" in slice_id
            or "\\" in slice_id
            or ".." in slice_id
            or any(ord(ch) < 32 for ch in slice_id)
        ):
            raise ValueError(f"Invalid slice_id for per-slice output: {slice_id!r}")
        validated.append((slice_id, slc))

    if slice_dir.is_dir():
        for entry in sorted(slice_dir.glob("slice-*.json")):
            if not entry.is_symlink() and entry.is_file():
                entry.unlink()

    slice_index: list[dict[str, Any]] = []
    for slice_id, slc in validated:
        slice_path = slice_dir / f"{slice_id}.json"
        write_json_file(slice_path, slc, compact=True, ensure_ascii=False)
        files_list = slc.get("files")
        slice_index.append(
            {
                "slice_id": slice_id,
                "path": str(slice_path),
                "file_count": len(files_list) if isinstance(files_list, list) else 0,
                "diff_lines": int(slc.get("diff_lines", 0)),
            }
        )
    return slice_dir, slice_index


def _load_safe_file_lines(
    root: Path,
    rel_file: str,
    *,
    max_file_bytes: int,
) -> tuple[list[str] | None, str | None]:
    cleaned = rel_file.strip().replace("\\", "/")
    if (
        not cleaned
        or cleaned.startswith("/")
        or PurePosixPath(cleaned).is_absolute()
        or Path(cleaned).is_absolute()
        or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha())
    ):
        return None, "path_outside_checkout"
    try:
        candidate = (root / cleaned).resolve()
    except OSError:
        return None, "path_outside_checkout"
    if candidate == root or not candidate.is_relative_to(root):
        return None, "path_outside_checkout"
    if not candidate.is_file():
        return None, "file_not_found"
    try:
        if candidate.stat().st_size > max_file_bytes:
            return None, "file_too_large"
        raw_bytes = candidate.read_bytes()
    except OSError:
        return None, "read_error"
    if b"\x00" in raw_bytes[:8192]:
        return None, "binary_file"
    text = raw_bytes.decode("utf-8", errors="replace")
    if not text:
        return [], None
    if text.endswith("\n"):
        text = text[:-1]
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")], None


def _slice_window_from_lines(
    rel_file: str,
    all_lines: list[str],
    start_line: int,
    end_line: int,
    *,
    context_lines: int,
    max_line_chars: int,
) -> dict[str, Any]:
    total_lines = len(all_lines)
    s_line = start_line
    e_line = end_line
    if s_line > 0 and e_line > 0 and e_line < s_line:
        s_line, e_line = e_line, s_line
    if s_line <= 0:
        s_line = 1
    if e_line <= 0:
        e_line = s_line

    if total_lines == 0 or s_line > total_lines or e_line > total_lines:
        return {
            "status": "unavailable",
            "reason": "line_out_of_range",
            "file": rel_file,
            "target_start": s_line,
            "target_end": e_line,
            "total_lines": total_lines,
        }

    t_start = s_line
    t_end = e_line
    ctx = max(0, int(context_lines))
    w_start = max(1, t_start - ctx)
    w_end = min(total_lines, t_end + ctx)

    extracted: list[str] = []
    truncated_lines = 0
    for line in all_lines[w_start - 1 : w_end]:
        if max_line_chars > 0 and len(line) > max_line_chars:
            extracted.append(f"{line[:max_line_chars]} ...[truncated]")
            truncated_lines += 1
        else:
            extracted.append(line)

    return {
        "status": "ok",
        "file": rel_file,
        "window_start": w_start,
        "window_end": w_end,
        "target_start": t_start,
        "target_end": t_end,
        "total_lines": total_lines,
        "lines": extracted,
        "truncated_lines": truncated_lines,
    }


def read_source_window(
    checkout_path: str | Path,
    rel_file: str,
    start_line: int,
    end_line: int,
    *,
    context_lines: int = DEFAULT_CONTEXT_LINES,
    max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> dict[str, Any]:
    """Safely read a bounded window of source lines inside ``checkout_path``."""
    root = Path(checkout_path).resolve()
    all_lines, err_reason = _load_safe_file_lines(root, rel_file, max_file_bytes=max_file_bytes)
    if err_reason is not None or all_lines is None:
        return {
            "status": "unavailable",
            "reason": err_reason or "unavailable",
            "file": rel_file,
        }
    return _slice_window_from_lines(
        rel_file,
        all_lines,
        start_line,
        end_line,
        context_lines=context_lines,
        max_line_chars=max_line_chars,
    )


def read_source_windows(
    checkout_path: str | Path,
    locations: list[tuple[str, int, int]],
    *,
    context_lines: int = DEFAULT_CONTEXT_LINES,
    max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> dict[tuple[str, int, int], dict[str, Any]]:
    """Batch-read deduplicated source windows with per-file caching inside ``checkout_path``."""
    root = Path(checkout_path).resolve()
    file_cache: dict[str, tuple[list[str] | None, str | None]] = {}
    windows: dict[tuple[str, int, int], dict[str, Any]] = {}

    for loc in locations:
        if loc in windows:
            continue
        rel_file, start_line, end_line = loc
        if rel_file not in file_cache:
            file_cache[rel_file] = _load_safe_file_lines(
                root, rel_file, max_file_bytes=max_file_bytes
            )
        all_lines, err_reason = file_cache[rel_file]
        if err_reason is not None or all_lines is None:
            windows[loc] = {
                "status": "unavailable",
                "reason": err_reason or "unavailable",
                "file": rel_file,
            }
        else:
            windows[loc] = _slice_window_from_lines(
                rel_file,
                all_lines,
                start_line,
                end_line,
                context_lines=context_lines,
                max_line_chars=max_line_chars,
            )
    return windows
