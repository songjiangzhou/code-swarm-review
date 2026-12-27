"""Deterministic track classification and bucket consolidation for diff slicing (L2)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import PurePosixPath
from typing import TypeVar

from core.models import SliceTrack

T = TypeVar("T")

_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".mdx", ".rst", ".txt", ".adoc"})
_DOC_BASENAME_PREFIXES: tuple[str, ...] = (
    "readme",
    "changelog",
    "license",
    "copying",
    "contributing",
    "code_of_conduct",
    "security",
)
_STRICT_TEST_DIR_SEGMENTS: frozenset[str] = frozenset(
    {"test", "tests", "__tests__", "e2e", "fixtures", "__fixtures__"}
)
_SPEC_DIR_SEGMENTS: frozenset[str] = frozenset({"spec", "specs"})
_BUILD_TXT_EXACT: frozenset[str] = frozenset({"cmakelists.txt"})
_BUILD_TXT_PREFIXES: tuple[str, ...] = ("requirements", "constraints")
_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".rb",
        ".php",
        ".cs",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".swift",
        ".scala",
        ".sql",
        ".sh",
    }
)
TRACK_ORDER: tuple[SliceTrack, ...] = ("production", "test", "docs")
CORE_SOFT_MAX_FILES = 5
CORE_DENSE_LINES_THRESHOLD = 250
TINY_SLICE_LINE_THRESHOLD = 30


def classify_file_track(path: str) -> SliceTrack:
    """Classify a repository-relative POSIX path into ``production``, ``test``, or ``docs``."""
    cleaned = path.strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return "production"
    posix = PurePosixPath(cleaned)
    parts_lower = [part.lower() for part in posix.parts if part and part != "."]
    if not parts_lower:
        return "production"
    filename = parts_lower[-1]
    dir_parts = parts_lower[:-1]
    suffix = posix.suffix.lower()
    stem = posix.stem.lower()

    if any(seg in _STRICT_TEST_DIR_SEGMENTS for seg in dir_parts):
        return "test"
    if any(seg in _SPEC_DIR_SEGMENTS for seg in dir_parts) and suffix in _CODE_EXTENSIONS:
        return "test"
    if filename == "conftest.py":
        return "test"
    if suffix in _CODE_EXTENSIONS and (
        filename.startswith("test_")
        or stem.endswith("_test")
        or stem.endswith(".test")
        or stem.endswith(".spec")
        or (suffix == ".rb" and stem.endswith("_spec"))
    ):
        return "test"

    is_build_txt = suffix == ".txt" and (
        filename in _BUILD_TXT_EXACT
        or any(
            stem == prefix or stem.startswith((f"{prefix}-", f"{prefix}_", f"{prefix}."))
            for prefix in _BUILD_TXT_PREFIXES
        )
    )
    if suffix in _DOC_EXTENSIONS and not is_build_txt:
        return "docs"
    if "docs" in dir_parts and suffix not in _CODE_EXTENSIONS:
        return "docs"
    if not suffix and any(
        filename == prefix or filename.startswith((f"{prefix}-", f"{prefix}_", f"{prefix}."))
        for prefix in _DOC_BASENAME_PREFIXES
    ):
        return "docs"

    return "production"


def resolve_track_soft_max_files(
    track: SliceTrack,
    max_files: int,
    comp_file_count: int,
    comp_diff_lines: int,
) -> int:
    """Return a tighter soft file cap for dense production components within ``max_files``."""
    if (
        track == "production"
        and max_files > CORE_SOFT_MAX_FILES
        and comp_file_count > CORE_SOFT_MAX_FILES
        and comp_diff_lines >= CORE_DENSE_LINES_THRESHOLD
    ):
        return CORE_SOFT_MAX_FILES
    return max_files


def _bucket_dirs(files: set[str]) -> set[str]:
    dirs: set[str] = set()
    for path in files:
        parent = PurePosixPath(path).parent.as_posix()
        dirs.add("" if parent == "." else parent)
    return dirs


def consolidate_track_buckets(
    buckets: list[tuple[SliceTrack, list[T]]],
    *,
    get_file: Callable[[T], str],
    get_lines: Callable[[T], int],
    is_oversized: Callable[[T], bool],
    max_files: int,
    max_lines: int,
    tiny_line_threshold: int = TINY_SLICE_LINE_THRESHOLD,
) -> list[tuple[SliceTrack, list[T]]]:
    """Consolidate buckets strictly within the same track and absorb tiny tail slices."""
    merged_tracks: list[SliceTrack] = []
    merged_units: list[list[T]] = []
    merged_files: list[set[str]] = []
    merged_lines: list[int] = []
    merged_oversized: list[bool] = []

    for track, bucket in buckets:
        b_files = {get_file(u) for u in bucket}
        b_lines = sum(get_lines(u) for u in bucket)
        b_oversized = any(is_oversized(u) for u in bucket)
        is_tiny = (not b_oversized) and b_lines < tiny_line_threshold

        placed = False
        if not b_oversized and not is_tiny:
            for idx in range(len(merged_units)):
                if merged_tracks[idx] != track or merged_oversized[idx]:
                    continue
                combined_files = len(merged_files[idx] | b_files)
                combined_lines = merged_lines[idx] + b_lines
                if combined_files > max_files or combined_lines > max_lines:
                    continue
                if (
                    track == "production"
                    and max_files > CORE_SOFT_MAX_FILES
                    and combined_files > CORE_SOFT_MAX_FILES
                    and combined_lines >= CORE_DENSE_LINES_THRESHOLD
                ):
                    continue
                merged_units[idx].extend(bucket)
                merged_files[idx].update(b_files)
                merged_lines[idx] = combined_lines
                placed = True
                break

        if not placed:
            merged_tracks.append(track)
            merged_units.append(list(bucket))
            merged_files.append(b_files)
            merged_lines.append(b_lines)
            merged_oversized.append(b_oversized)

    # Second pass: absorb remaining tiny tail buckets (< tiny_line_threshold) into the best-fit
    # same-track non-oversized bucket (preferring shared parent directory, staying within soft cap, then lightest load).
    idx = len(merged_units) - 1
    while idx >= 0:
        if merged_oversized[idx] or merged_lines[idx] >= tiny_line_threshold:
            idx -= 1
            continue
        track = merged_tracks[idx]
        tail_files = merged_files[idx]
        tail_lines = merged_lines[idx]
        tail_dirs = _bucket_dirs(tail_files)
        best_target: int | None = None
        best_key: tuple[int, int, int, int] | None = None
        for cand_idx in range(len(merged_units)):
            if cand_idx == idx or merged_tracks[cand_idx] != track or merged_oversized[cand_idx]:
                continue
            combined_files = len(merged_files[cand_idx] | tail_files)
            if combined_files > max_files:
                continue
            if merged_lines[cand_idx] + tail_lines > max_lines:
                continue
            shares_dir = 0 if (tail_dirs & _bucket_dirs(merged_files[cand_idx])) else 1
            exceeds_soft = (
                1
                if (track == "production" and max_files > CORE_SOFT_MAX_FILES and combined_files > CORE_SOFT_MAX_FILES)
                else 0
            )
            key = (shares_dir, exceeds_soft, merged_lines[cand_idx], cand_idx)
            if best_key is None or key < best_key:
                best_key = key
                best_target = cand_idx
        if best_target is not None:
            merged_units[best_target].extend(merged_units[idx])
            merged_files[best_target].update(tail_files)
            merged_lines[best_target] += tail_lines
            del merged_tracks[idx]
            del merged_units[idx]
            del merged_files[idx]
            del merged_lines[idx]
            del merged_oversized[idx]
        idx -= 1

    return list(zip(merged_tracks, merged_units, strict=True))
