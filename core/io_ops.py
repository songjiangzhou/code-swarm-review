"""Controlled UTF-8 text and atomic JSON file IO boundary (L1 infrastructure)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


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
