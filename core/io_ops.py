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
) -> None:
    """Serialize ``payload`` as formatted JSON with a trailing newline and write atomically."""
    serialized = (
        json.dumps(payload, indent=2, sort_keys=sort_keys, ensure_ascii=ensure_ascii) + "\n"
    )
    atomic_write_text(path, serialized)
