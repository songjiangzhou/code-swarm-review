"""Publish-phase helpers for inline diff clamping and comment URL hydration."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.config import CSRConfig, load_config
from core.fingerprints import parse_finding_tags
from core.git_ops import resolve_default_branch_sha
from core.io_ops import (
    DEFAULT_CONTEXT_LINES,
    read_json_file,
    read_source_windows,
    write_json_file,
)
from core.models import InlineComment, Pass1Finding, ReviewState, TrackedFinding
from core.pass2_dossier import (
    build_empty_verdicts_payload,
    build_pass2_dossier,
    collect_dossier_locations,
    extract_open_prior_findings,
)
from core.pass2_ops import cluster_pass1_findings
from core.scm import SCMAdapter, SCMError
from core.scoring import detect_local_oscillation_warnings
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


def validate_bootstrap_plugin(
    repo_root: str,
    init_config: CSRConfig,
    *,
    provider_override: str | None,
    trust_working_tree_plugin: bool,
    resolve_default_sha: Callable[[str], str | None] = resolve_default_branch_sha,
) -> None:
    """Reject untrusted working-tree scm config before base_sha is verified."""
    if trust_working_tree_plugin:
        return
    default_sha = resolve_default_sha(repo_root)
    if default_sha is not None:
        default_config = load_config(repo_root, base_sha=default_sha)
        if provider_override:
            if default_config.scm.options == init_config.scm.options:
                return
            raise ValueError(
                "Refusing to load untrusted scm.options from working-tree "
                ".csr/config.json (differs from default branch scm config) before base_sha "
                "is verified; pass --trust-working-tree-plugin to explicitly allow it."
            )
        if default_config.scm == init_config.scm:
            return
        changed_fields: list[str] = []
        if default_config.scm.plugin_module != init_config.scm.plugin_module:
            changed_fields.append("scm.plugin_module")
        if default_config.scm.provider != init_config.scm.provider:
            changed_fields.append("scm.provider")
        if default_config.scm.options != init_config.scm.options:
            changed_fields.append("scm.options")
        changed_summary = ", ".join(changed_fields) or "scm config"
        raise ValueError(
            f"Refusing to load untrusted {changed_summary} from working-tree "
            ".csr/config.json (differs from default branch scm config) before base_sha "
            "is verified; pass --trust-working-tree-plugin to explicitly allow it or "
            "--provider to use a registered provider."
        )
    untrusted_fields: list[str] = []
    if not provider_override and init_config.scm.plugin_module:
        untrusted_fields.append("scm.plugin_module")
    if init_config.scm.options:
        untrusted_fields.append("scm.options")
    if not untrusted_fields:
        return
    untrusted_summary = ", ".join(untrusted_fields)
    hint = (
        "pass --trust-working-tree-plugin to explicitly allow it or "
        "--provider to use a registered provider."
        if untrusted_fields == ["scm.plugin_module"]
        else "pass --trust-working-tree-plugin to explicitly allow it."
    )
    raise ValueError(
        f"Refusing to load untrusted {untrusted_summary} from working-tree "
        f".csr/config.json before base_sha is verified; {hint}"
    )


def safe_get_viewer_login(adapter: SCMAdapter) -> str | None:
    """Best-effort lookup of the authenticated SCM viewer login."""
    try:
        login = adapter.get_viewer_login()
    except SCMError:
        return None
    if isinstance(login, str) and login.strip():
        return login.strip()
    return None


def resolve_addressed_threads(
    adapter: SCMAdapter,
    pr_key: str,
    findings: list[TrackedFinding],
) -> tuple[list[str], list[str]]:
    """Best-effort auto-resolution for CSR-owned inline threads verified as ``addressed``."""
    addressed_ids = {
        f.id
        for f in findings
        if f.status.strip().lower() == "addressed"
        and f.diff_scope.strip().lower() == "in_diff"
    }
    if not addressed_ids:
        return [], []
    closed_ids = {
        f.id
        for f in findings
        if f.status.strip().lower() in ("addressed", "dismissed")
    }
    try:
        threads = adapter.list_review_threads(pr_key)
    except SCMError as exc:
        return [], [f"auto_resolve_addressed skipped because list_review_threads failed: {exc}"]

    resolved_ids: list[str] = []
    warnings: list[str] = []
    for thread in threads:
        if thread.is_resolved or not thread.id or not thread.comments:
            continue
        # Only auto-resolve threads originated by CSR (root comment carries finding tags).
        thread_fids = {
            fid
            for tag in parse_finding_tags(thread.comments[0].body)
            if (fid := str(tag.get("id", "")).strip())
        }
        if not thread_fids or not (thread_fids & addressed_ids) or not (thread_fids <= closed_ids):
            continue
        try:
            adapter.resolve_review_thread(pr_key, thread.id)
            resolved_ids.append(thread.id)
        except (SCMError, ValueError) as exc:
            warnings.append(f"Failed to resolve thread {thread.id}: {exc}")
    return resolved_ids, warnings


def load_cluster_aliases(clusters_path: Path | None) -> dict[str, str] | None:
    """Load ``alias_to_canonical`` mapping produced by ``core.cli prepare-pass2``."""
    if clusters_path is None:
        return None
    raw = read_json_file(clusters_path)
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in clusters file: {clusters_path}")
    aliases_raw = raw.get("alias_to_canonical")
    if aliases_raw is None:
        return {}
    if not isinstance(aliases_raw, dict):
        raise ValueError(f"Expected object for 'alias_to_canonical' in {clusters_path}")
    aliases: dict[str, str] = {}
    for k, v in aliases_raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"Expected string mapping in 'alias_to_canonical' of {clusters_path}")
        aliases[k] = v
    return aliases


def run_prepare_pass2(
    findings: list[Pass1Finding],
    out_path: Path,
    *,
    preflight_path: Path | None = None,
    context_lines: int = DEFAULT_CONTEXT_LINES,
    verdicts_out: Path | None = None,
) -> dict[str, Any]:
    """Execute Pass 2 pre-clustering with optional Dossier pre-packing and short-circuit."""
    if context_lines < 0:
        raise ValueError("--context-lines must be >= 0")
    if verdicts_out is not None and preflight_path is None:
        raise ValueError("--verdicts-out requires --preflight")

    clustered = cluster_pass1_findings(findings)
    resolved_out = out_path.resolve()

    if preflight_path is None:
        write_json_file(resolved_out, clustered)
        return {
            "out_path": str(resolved_out),
            "raw_count": clustered["raw_count"],
            "cluster_count": clustered["cluster_count"],
            "deduped_count": clustered["deduped_count"],
        }

    raw_preflight = read_json_file(preflight_path)
    if not isinstance(raw_preflight, dict):
        raise ValueError(f"Expected JSON object in preflight file: {preflight_path}")

    open_prior = extract_open_prior_findings(raw_preflight)
    locations = collect_dossier_locations(clustered, open_prior)
    checkout_raw = raw_preflight.get("checkout")
    checkout_path = (
        str(checkout_raw.get("checkout_path", "")).strip()
        if isinstance(checkout_raw, dict)
        else ""
    )
    windows_by_loc = (
        read_source_windows(checkout_path, locations, context_lines=context_lines)
        if checkout_path and locations
        else {}
    )
    dossier = build_pass2_dossier(clustered, raw_preflight, windows_by_loc)
    write_json_file(resolved_out, dossier)

    skipped_verdicts_written = False
    verdicts_out_str: str | None = None
    if dossier["can_skip_pass2"] and verdicts_out is not None:
        resolved_verdicts = verdicts_out.resolve()
        write_json_file(resolved_verdicts, build_empty_verdicts_payload())
        skipped_verdicts_written = True
        verdicts_out_str = str(resolved_verdicts)

    return {
        "out_path": str(resolved_out),
        "raw_count": dossier["raw_count"],
        "cluster_count": dossier["cluster_count"],
        "deduped_count": dossier["deduped_count"],
        "open_prior_count": len(open_prior),
        "can_skip_pass2": dossier["can_skip_pass2"],
        "skipped_verdicts_written": skipped_verdicts_written,
        "verdicts_out": verdicts_out_str,
    }


def collect_publish_slices_and_warnings(
    preflight_path: Path,
    preflight: dict[str, Any],
    final_data: dict[str, Any],
    *,
    prior_state: ReviewState,
    findings: list[TrackedFinding],
    round_num: int,
    strictness: int,
) -> tuple[list[str], list[str]]:
    """Collect checked slice labels, existing warnings, and adjacent-round oscillation warnings."""
    checked_slices: list[str] = []
    warnings = [str(w) for w in (preflight.get("warnings") or [])]
    slices_path = preflight_path.parent / "slices.json"
    if slices_path.is_file():
        slices_data = read_json_file(slices_path)
        for sl in slices_data.get("slices", []):
            files_preview = ", ".join(str(p) for p in sl.get("files", []))
            checked_slices.append(f"{sl.get('slice_id', 'slice')}: {files_preview}")
        warnings.extend(str(w) for w in slices_data.get("warnings", []))
    mode = str(final_data.get("mode") or preflight.get("mode") or "FULL").upper()
    warnings.extend(
        detect_local_oscillation_warnings(
            prior_state,
            findings,
            round_num=round_num,
            mode=mode,
            strictness=strictness,
        )
    )
    return checked_slices, warnings
