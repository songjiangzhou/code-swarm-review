"""Pure L2 bucket packing, risk isolation, and affinity consolidation for slicing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

_HIGH_RISK_TOKENS: frozenset[str] = frozenset({"HIGH", "CRITICAL"})


@dataclass
class DiffUnit:
    """Normalized sliceable diff unit (one file or a split hunk chunk of a file)."""

    file_path: str
    old_path: str | None
    is_rename: bool
    hunks: list[dict[str, Any]]
    diff_lines: int
    oversized_hunk: bool = False
    unit_index: int = 0


def extract_high_risk_files(normalized_edges: list[dict[str, Any]]) -> frozenset[str]:
    """Return file paths participating in any HIGH or CRITICAL risk edge."""
    high_risk: set[str] = set()
    for edge in normalized_edges:
        is_high = str(edge.get("risk", "")).strip().upper() in _HIGH_RISK_TOKENS
        if not is_high:
            labels = edge.get("risk_labels")
            if isinstance(labels, list):
                is_high = any(
                    str(label).strip().upper() in _HIGH_RISK_TOKENS for label in labels
                )
        if is_high:
            src = edge.get("source_file")
            dst = edge.get("target_file")
            if isinstance(src, str) and src:
                high_risk.add(src)
            if isinstance(dst, str) and dst:
                high_risk.add(dst)
    return frozenset(high_risk)


def _dir_parts(path: str) -> tuple[str, ...]:
    parent = PurePosixPath(path).parent
    if parent.as_posix() in {"", "."}:
        return ()
    return parent.parts


def shared_dir_depth(files_a: set[str], files_b: set[str]) -> int:
    """Return the deepest shared non-empty parent directory prefix across two file sets."""
    if not files_a or not files_b:
        return 0
    parts_a = [_dir_parts(p) for p in files_a]
    parts_b = [_dir_parts(p) for p in files_b]
    best = 0
    for pa in parts_a:
        if len(pa) <= best:
            continue
        for pb in parts_b:
            if len(pb) <= best:
                continue
            depth = 0
            for seg_a, seg_b in zip(pa, pb, strict=False):
                if seg_a != seg_b:
                    break
                depth += 1
            if depth > best:
                best = depth
    return best


def pack_units_for_component(
    component_units: list[DiffUnit],
    adjacency: dict[str, dict[str, float]],
    file_weight: dict[str, float],
    max_files: int,
    max_lines: int,
) -> list[list[DiffUnit]]:
    """Greedily pack coupled units within a connected component under capacity bounds."""
    remaining = list(component_units)
    buckets: list[list[DiffUnit]] = []

    while remaining:
        remaining.sort(
            key=lambda u: (-file_weight.get(u.file_path, 0.0), u.file_path, u.unit_index)
        )
        seed = remaining.pop(0)
        bucket: list[DiffUnit] = [seed]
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


def pack_units_sequential(
    units: list[DiffUnit],
    max_files: int,
    max_lines: int,
) -> list[list[DiffUnit]]:
    """Sequentially pack uncoupled directory-grouped units under capacity bounds."""
    buckets: list[list[DiffUnit]] = []
    current: list[DiffUnit] = []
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


def _is_locked_oversized(bucket: list[DiffUnit], max_lines: int) -> bool:
    half_limit = max_lines // 2
    return any(u.oversized_hunk and u.diff_lines > half_limit for u in bucket)


def consolidate_buckets(
    buckets: list[list[DiffUnit]],
    *,
    max_files: int,
    max_lines: int,
    tail_slack_lines: int,
    high_risk_files: frozenset[str],
    soft_max_files: int | None = None,
    dense_lines_threshold: int = 250,
    tiny_line_threshold: int = 30,
) -> list[list[DiffUnit]]:
    """Merge small slice buckets via affinity Best-Fit with risk isolation and tail slack."""
    merged: list[list[DiffUnit]] = []
    merged_files: list[set[str]] = []
    merged_lines: list[int] = []
    merged_locked: list[bool] = []
    merged_high_risk: list[bool] = []

    hard_max_lines = max_lines + tail_slack_lines
    enforce_soft = soft_max_files is not None and max_files > soft_max_files

    for bucket in buckets:
        b_files = {u.file_path for u in bucket}
        b_lines = sum(u.diff_lines for u in bucket)
        b_locked = _is_locked_oversized(bucket, max_lines)
        b_high = any(f in high_risk_files for f in b_files)

        best_idx: int | None = None
        best_key: tuple[int, int, int, int, int] | None = None

        if not b_locked:
            for idx in range(len(merged)):
                if merged_locked[idx]:
                    continue
                combined_files = len(merged_files[idx] | b_files)
                if combined_files > max_files:
                    continue
                target_lines = merged_lines[idx]
                line_limit = (
                    hard_max_lines
                    if min(target_lines, b_lines) <= tail_slack_lines
                    else max_lines
                )
                combined_lines = target_lines + b_lines
                if combined_lines > line_limit:
                    continue

                exceeds_soft = 0
                if enforce_soft and soft_max_files is not None:
                    is_tiny_pair = min(target_lines, b_lines) < tiny_line_threshold
                    if (
                        not is_tiny_pair
                        and combined_files > soft_max_files
                        and combined_lines >= dense_lines_threshold
                    ):
                        continue
                    if combined_files > soft_max_files:
                        exceeds_soft = 1

                depth = shared_dir_depth(merged_files[idx], b_files)
                same_risk = b_high == merged_high_risk[idx]
                if not same_risk:
                    high_side = (
                        (b_files & high_risk_files)
                        if b_high
                        else (merged_files[idx] & high_risk_files)
                    )
                    low_side = merged_files[idx] if b_high else b_files
                    if not high_side or not all(
                        shared_dir_depth({lf}, high_side) >= 1 for lf in low_side
                    ):
                        continue

                key = (
                    exceeds_soft,
                    -depth,
                    0 if same_risk else 1,
                    line_limit - combined_lines,
                    idx,
                )
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx

        if best_idx is not None:
            merged[best_idx].extend(bucket)
            merged_files[best_idx].update(b_files)
            merged_lines[best_idx] += b_lines
            merged_high_risk[best_idx] = merged_high_risk[best_idx] or b_high
        else:
            merged.append(list(bucket))
            merged_files.append(b_files)
            merged_lines.append(b_lines)
            merged_locked.append(b_locked)
            merged_high_risk.append(b_high)

    return merged
