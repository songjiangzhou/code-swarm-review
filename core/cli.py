"""Unified CLI entrypoint bridging code-swarm-review skills to deterministic core modules."""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core import __version__
from core.config import CSRConfig, SCMConfig, load_base_constitution, load_config, read_base_file
from core.fingerprints import (
    is_csr_metadata_comment,
    parse_dismiss_commands,
    parse_finding_tags,
    parse_state_tag,
)
from core.git_ops import (
    commit_exists_locally,
    compute_same_base_tree_diff,
    read_commit_file_history,
    resolve_default_branch_sha,
    validate_sha,
)
from core.io_ops import (
    load_review_intent,
    read_json_file,
    read_text_file,
    write_json_file,
    write_slice_files,
)
from core.memory import (
    compute_adoption_evidence,
    render_daily_digest,
    update_noise_memory,
)
from core.memory_store import (
    load_noise_memory,
    save_noise_memory,
    sync_auto_rules_md,
)
from core.models import (
    AutoApproveDecision,
    FeedbackRecord,
    NoiseMemory,
    Pass1Finding,
    Pass2Verdict,
    PRComment,
    PRInfo,
    ReviewState,
    ReviewThread,
    SCMCapabilities,
    ScoreResult,
    TrackedFinding,
    normalize_enum_fields,
    to_dict,
)
from core.publish_ops import (
    clamp_inline_comments_to_diff,
    extract_right_side_hunk_ranges,
    hydrate_inline_comment_urls,
    load_cluster_aliases,
    resolve_addressed_threads,
    run_prepare_pass2,
    safe_get_viewer_login,
    validate_bootstrap_plugin,
)
from core.renderer import (
    render_inline_comments,
    render_outside_diff_markdown,
    render_summary_markdown,
)
from core.resolve_ops import register_resolve_subcommands
from core.scm import SCMAdapter, SCMError, load_adapter
from core.scoring import compute_score, evaluate_auto_approve, risk_rank
from core.slicer import build_slices, parse_unified_diff
from core.slicing_graph import build_co_change_edges
from core.state import (
    OPEN_STATUSES,
    apply_pass2_verdicts,
    dedup_pass1_findings,
    is_newer_or_equal_timestamp,
    sync_review_state,
)
from core.worktree import ReviewCheckout, cleanup_checkout, prepare_checkout, validate_pr_id

_THUMBS_UP_TOKENS: frozenset[str] = frozenset({"+1", "thumbs_up"})
_THUMBS_DOWN_TOKENS: frozenset[str] = frozenset({"-1", "thumbs_down"})
_TZ_OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")


def _pr_key(pr_info: PRInfo) -> str:
    """Return canonical PR key matching worktree/adapter conventions."""
    return str(pr_info.number) if pr_info.number > 0 else pr_info.id


def _resolve_repo_root(repo_root: str) -> str:
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root does not exist: {repo_root}")
    return str(root)


_read_json = read_json_file
_write_json = write_json_file


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


_commit_exists_locally = commit_exists_locally


def _try_same_base_tree_diff(
    adapter: SCMAdapter, repo_root: str, pr_base_sha: str, old_head: str, new_head: str
) -> tuple[str | None, str | None]:
    try:
        shas = tuple(
            validate_sha(s, k)
            for k, s in (("pr_base_sha", pr_base_sha), ("old_head_sha", old_head), ("new_head_sha", new_head))
        )
    except ValueError as exc:
        return None, str(exc)
    for sha in shas:
        if not _commit_exists_locally(repo_root, sha):
            with contextlib.suppress(SCMError, ValueError):
                adapter.fetch_commit(repo_root, sha)
    return compute_same_base_tree_diff(repo_root, shas[0], shas[1], shas[2])


def _validate_date_str(date_str: str) -> str:
    try:
        parsed = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid date {date_str!r}; expected YYYY-MM-DD") from exc
    return parsed.strftime("%Y-%m-%d")


def _parse_tz_window(date_str: str, tz_offset: str) -> tuple[str, str]:
    valid_date = _validate_date_str(date_str)
    year, month, day = (int(part) for part in valid_date.split("-"))
    cleaned = tz_offset.strip()
    if cleaned.upper() == "Z":
        tz = timezone.utc
    else:
        match = _TZ_OFFSET_RE.fullmatch(cleaned)
        if not match:
            raise ValueError(
                f"Invalid --tz-offset {tz_offset!r}; expected 'Z' or '±HH:MM' (e.g. '+08:00')"
            )
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3))
        if hours > 23 or minutes > 59:
            raise ValueError(f"Timezone offset out of range: {tz_offset!r}")
        tz = timezone(timedelta(hours=hours, minutes=minutes) * sign)

    start_utc = datetime(year, month, day, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    end_utc = datetime(year, month, day, 23, 59, 59, tzinfo=tz).astimezone(timezone.utc)
    return (
        start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _sanitize_branch_filename(branch: str) -> str:
    cleaned = branch.strip()
    if (
        not cleaned
        or ".." in cleaned
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
    ):
        raise ValueError(f"Invalid target branch name: {branch!r}")
    return cleaned.replace("/", "__").replace("\\", "__")


def _load_base_artifacts(
    repo_root: str, base_sha: str
) -> tuple[CSRConfig, str, str, str, list[str], dict[str, Any]]:
    base_config = load_config(repo_root, base_sha=base_sha)
    base_rules_md = read_base_file(repo_root, base_sha, ".csr/rules.md") or ""
    pos_rules_md, sup_rules_md, const_sources = load_base_constitution(
        repo_root, base_sha, base_config, base_rules_md
    )
    raw_noise = read_base_file(repo_root, base_sha, ".csr/noise-memory.json")
    if raw_noise and raw_noise.strip():
        try:
            noise_data = json.loads(raw_noise)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in base .csr/noise-memory.json: {exc}") from exc
        base_noise_memory = to_dict(NoiseMemory.from_dict(noise_data))
    else:
        base_noise_memory = to_dict(NoiseMemory())
    return base_config, base_rules_md, pos_rules_md, sup_rules_md, const_sources, base_noise_memory


def _load_adapter_with_override(
    scm_config: SCMConfig,
    repo_root: str,
    provider_override: str | None = None,
) -> SCMAdapter:
    if provider_override:
        effective_cfg = replace(scm_config, provider=provider_override, plugin_module=None)
        return load_adapter(effective_cfg, repo_root)
    return load_adapter(scm_config, repo_root)


def _extract_changed_paths(diff_text: str) -> list[str]:
    """Collect both new and old paths (for rename safety) from a unified diff."""
    paths: list[str] = []
    seen: set[str] = set()
    for fd in parse_unified_diff(diff_text):
        for candidate in (fd.path, fd.old_path):
            if candidate and candidate not in seen:
                seen.add(candidate)
                paths.append(candidate)
    return paths


_resolve_default_branch_sha = resolve_default_branch_sha


def _validate_bootstrap_plugin(
    repo_root: str,
    init_config: CSRConfig,
    *,
    provider_override: str | None,
    trust_working_tree_plugin: bool,
) -> None:
    validate_bootstrap_plugin(
        repo_root,
        init_config,
        provider_override=provider_override,
        trust_working_tree_plugin=trust_working_tree_plugin,
        resolve_default_sha=_resolve_default_branch_sha,
    )


def _cmd_preflight(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    init_config = load_config(repo_root, base_sha=None)
    _validate_bootstrap_plugin(
        repo_root,
        init_config,
        provider_override=args.provider,
        trust_working_tree_plugin=args.trust_working_tree_plugin,
    )
    adapter = _load_adapter_with_override(
        init_config.scm, repo_root, provider_override=args.provider
    )
    pr_info = adapter.get_pr(args.pr)
    pr_key = validate_pr_id(_pr_key(pr_info))
    review_intent_md, review_intent_source = load_review_intent(args.intent_file, pr_title=pr_info.title, pr_body=pr_info.body)

    checkout: ReviewCheckout | None = None
    try:
        # Load authoritative base-branch config/rules/memory immediately when base_sha is local.
        # If base_sha isn't fetched yet (e.g., fresh clone), prepare_checkout runs first so
        # fetch_pr_head can bring in history, and we clean up the worktree on any error.
        if _commit_exists_locally(repo_root, pr_info.base_sha):
            base_config, base_rules_md, pos_rules_md, sup_rules_md, const_sources, base_noise_memory = _load_base_artifacts(
                repo_root, pr_info.base_sha
            )
            if base_config.scm != init_config.scm:
                adapter = _load_adapter_with_override(base_config.scm, repo_root, provider_override=args.provider)
            checkout = prepare_checkout(repo_root, pr_info, adapter, keep_worktree=args.keep_worktree)
        else:
            checkout = prepare_checkout(repo_root, pr_info, adapter, keep_worktree=args.keep_worktree)
            if not _commit_exists_locally(repo_root, pr_info.base_sha):
                with contextlib.suppress(SCMError, ValueError):
                    adapter.fetch_commit(repo_root, validate_sha(pr_info.base_sha.strip(), "base_sha"))
            base_config, base_rules_md, pos_rules_md, sup_rules_md, const_sources, base_noise_memory = _load_base_artifacts(
                repo_root, pr_info.base_sha
            )
            if base_config.scm != init_config.scm:
                adapter = _load_adapter_with_override(base_config.scm, repo_root, provider_override=args.provider)

        pr_comments = adapter.list_pr_comments(pr_key)
        threads = adapter.list_review_threads(pr_key)
        prior_state = sync_review_state(pr_info, pr_comments, threads)

        round_num = prior_state.round + 1
        warnings: list[str] = []
        full_diff_text = adapter.get_pr_diff(pr_key)

        incremental_source = "full"
        if not args.full and prior_state.last_reviewed_commit:
            last_commit, current_head = prior_state.last_reviewed_commit.strip(), pr_info.head_sha.strip()
            if last_commit and current_head and last_commit == current_head:
                diff_text, mode, incremental_source = "", "INCREMENTAL", "same_head"
            else:
                try:
                    diff_text = adapter.get_pr_diff(pr_key, base_sha=last_commit, head_sha=current_head)
                    mode, incremental_source = "INCREMENTAL", "range"
                except SCMError as exc:
                    tree_diff, reason = _try_same_base_tree_diff(
                        adapter, repo_root, pr_info.base_sha.strip(), last_commit, current_head
                    )
                    if tree_diff is not None:
                        diff_text, mode, incremental_source = tree_diff, "INCREMENTAL", "same_base_tree"
                    else:
                        warnings.append(
                            f"Incremental diff {last_commit}..{current_head} unavailable "
                            f"({exc}; same-base tree diff unavailable: {reason}); falling back to FULL diff."
                        )
                        diff_text, mode = full_diff_text, "FULL"
                except ValueError as exc:
                    warnings.append(
                        f"Incremental diff {last_commit}..{current_head} unavailable ({exc}); falling back to FULL diff."
                    )
                    diff_text, mode = full_diff_text, "FULL"
        else:
            diff_text, mode = full_diff_text, "FULL"

        run_dir = Path(repo_root) / ".csr" / "runs" / f"pr-{pr_key}" / f"round-{round_num}"
        run_dir.mkdir(parents=True, exist_ok=True)
        full_diff_path = run_dir / "full.diff"
        full_diff_path.write_text(full_diff_text, encoding="utf-8")

        diff_path = run_dir / ("incremental.diff" if mode == "INCREMENTAL" else "full.diff")
        if diff_path != full_diff_path:
            diff_path.write_text(diff_text, encoding="utf-8")

        out_path = Path(args.out).resolve() if args.out else (run_dir / "preflight.json")
        preflight_payload = {
            "pr_key": pr_key,
            "round": round_num,
            "mode": mode,
            "incremental_source": incremental_source,
            "pr_info": to_dict(pr_info),
            "checkout": to_dict(checkout),
            "config": to_dict(base_config),
            "provider_override": args.provider,
            "capabilities": to_dict(adapter.capabilities()),
            "prior_state": to_dict(prior_state),
            "diff_path": str(diff_path),
            "full_diff_path": str(full_diff_path),
            "base_rules_md": base_rules_md,
            "review_intent_md": review_intent_md, "review_intent_source": review_intent_source,
            "base_positive_rules_md": pos_rules_md,
            "base_suppressed_rules_md": sup_rules_md,
            "constitution_sources": const_sources,
            "base_noise_memory": base_noise_memory,
            "warnings": warnings,
        }
        _write_json(out_path, preflight_payload)
    except Exception:
        if checkout is not None:
            with contextlib.suppress(Exception):
                cleanup_checkout(replace(checkout, keep_worktree=False))
        raise

    _emit_json({
        "preflight_path": str(out_path), "pr_key": pr_key, "round": round_num,
        "mode": mode, "checkout_path": checkout.checkout_path, "diff_path": str(diff_path),
    })
    return 0


def _cmd_slice(args: argparse.Namespace) -> int:
    diff_path = Path(args.diff_file)
    if not diff_path.is_file():
        raise FileNotFoundError(f"Diff file not found: {diff_path}")
    diff_text = diff_path.read_text(encoding="utf-8")

    graph_edges: list[dict[str, Any]] = []
    no_graph_warning: str | None = None
    if args.graph_edges:
        raw_edges = _read_json(Path(args.graph_edges))
        if isinstance(raw_edges, list):
            graph_edges = raw_edges
        elif isinstance(raw_edges, dict) and isinstance(raw_edges.get("edges"), list):
            graph_edges = raw_edges["edges"]
        else:
            raise ValueError(f"Expected JSON array or {{'edges': [...]}} in {args.graph_edges}")
    elif not args.allow_no_graph:
        raise ValueError(
            "--graph-edges is required for graph-backed slicing "
            "(pass --allow-no-graph to explicitly fall back to directory-proximity slicing)."
        )
    else:
        no_graph_warning = "Graph context unavailable (--allow-no-graph): sliced by directory proximity only."

    file_outlines: dict[str, list[dict[str, Any]]] | None = None
    if args.outlines:
        raw_outlines = _read_json(Path(args.outlines))
        if not isinstance(raw_outlines, dict):
            raise ValueError(f"Expected JSON object in {args.outlines}")
        file_outlines = raw_outlines

    repo_root = _resolve_repo_root(args.repo_root)
    config = load_config(repo_root, base_sha=args.base_sha)
    co_change_edges: list[dict[str, Any]] | None = None
    if not args.no_co_change:
        changed_paths = set(_extract_changed_paths(diff_text))
        if changed_paths:
            history = read_commit_file_history(repo_root, args.base_sha)
            co_change_edges = build_co_change_edges(history, target_files=changed_paths)
    manifest = build_slices(
        diff_text=diff_text,
        graph_edges=graph_edges,
        file_outlines=file_outlines,
        ignore_patterns=config.ignore_patterns,
        co_change_edges=co_change_edges,
        max_files=config.slicer.max_files,
        max_lines=config.slicer.max_lines,
        tail_slack_lines=config.slicer.tail_slack_lines,
    )
    if no_graph_warning:
        manifest.warnings.append(no_graph_warning)
    out_path = Path(args.out).resolve()
    manifest_dict = to_dict(manifest)
    slice_dir, slice_index = write_slice_files(out_path, manifest_dict["slices"])
    _write_json(out_path, manifest_dict)
    _emit_json({"out_path": str(out_path), "slice_dir": str(slice_dir), "slice_count": len(manifest.slices), "total_diff_lines": manifest.total_diff_lines, "slices": slice_index})
    return 0


def _load_pass1_findings(pass1_dir: Path) -> list[Pass1Finding]:
    if not pass1_dir.is_dir():
        raise FileNotFoundError(f"Pass 1 directory not found: {pass1_dir}")

    findings: list[Pass1Finding] = []
    for json_file in sorted(pass1_dir.glob("*.json")):
        raw = _read_json(json_file)
        if isinstance(raw, list):
            slice_id = json_file.stem
            items = raw
        elif isinstance(raw, dict) and isinstance(raw.get("findings"), list):
            slice_id = str(raw.get("slice_id", json_file.stem))
            items = raw["findings"]
        else:
            raise ValueError(
                f"Expected JSON array or {{'slice_id', 'findings': [...]}} in {json_file}"
            )

        for entry in items:
            if not isinstance(entry, dict):
                raise ValueError(f"Expected finding object in {json_file}")
            normalized = normalize_enum_fields(entry, upper=("severity",), lower=("diff_scope",))
            normalized.setdefault("slice_id", slice_id)
            findings.append(Pass1Finding.from_dict(normalized))
    return findings


def _load_verdicts(verdicts_path: Path) -> tuple[list[Pass2Verdict], dict[str, str]]:
    raw = _read_json(verdicts_path)
    if isinstance(raw, list):
        raw_verdicts = raw
        raw_prior_updates: dict[str, Any] = {}
    elif isinstance(raw, dict):
        if "verdicts" not in raw or not isinstance(raw["verdicts"], list):
            raise ValueError(f"Expected list for 'verdicts' in {verdicts_path}")
        raw_verdicts = raw["verdicts"]
        raw_prior_updates = raw.get("prior_updates", {})
        if not isinstance(raw_prior_updates, dict):
            raise ValueError(f"Expected object for 'prior_updates' in {verdicts_path}")
    else:
        raise ValueError(
            f"Expected JSON array or {{'verdicts': [...], 'prior_updates': {{...}}}} in {verdicts_path}"
        )

    verdicts: list[Pass2Verdict] = []
    for item in raw_verdicts:
        norm = normalize_enum_fields(item, upper=("verdict", "severity"))
        if isinstance(norm, dict) and norm.get("drop_suggested_fix_code") is None:
            norm["drop_suggested_fix_code"] = False
        verdicts.append(Pass2Verdict.from_dict(norm))
    prior_updates = {str(k): str(v) for k, v in raw_prior_updates.items()}
    return verdicts, prior_updates


def _cmd_prepare_pass2(args: argparse.Namespace) -> int:
    _emit_json(run_prepare_pass2(_load_pass1_findings(Path(args.pass1_dir)), Path(args.out), preflight_path=Path(args.preflight) if args.preflight else None, context_lines=args.context_lines, verdicts_out=Path(args.verdicts_out) if args.verdicts_out else None))
    return 0


def _cmd_validate_pass2(args: argparse.Namespace) -> int:
    preflight = _read_json(Path(args.preflight))
    pr_info = PRInfo.from_dict(preflight["pr_info"])
    base_config = CSRConfig.from_dict(preflight["config"])
    prior_state = ReviewState.from_dict(preflight["prior_state"])
    capabilities = SCMCapabilities.from_dict(preflight.get("capabilities", {}))
    mode = str(preflight.get("mode", "FULL")).upper()
    incremental = mode == "INCREMENTAL"

    risk_level = args.risk_level.strip().upper()
    risk_rank(risk_level)

    raw_pass1 = _load_pass1_findings(Path(args.pass1_dir))
    deduped_pass1 = dedup_pass1_findings(raw_pass1)
    verdicts, prior_updates = _load_verdicts(Path(args.verdicts))
    cluster_aliases = load_cluster_aliases(Path(args.clusters) if args.clusters else None)

    updated_findings, validated_verdicts = apply_pass2_verdicts(
        pass1_findings=raw_pass1,
        verdicts=verdicts,
        prior_updates=prior_updates,
        prior_state=prior_state,
        incremental=incremental,
        strictness=base_config.strictness,
        cluster_aliases=cluster_aliases,
    )
    score_result = compute_score(updated_findings, strictness=base_config.strictness)

    diff_file = Path(preflight.get("full_diff_path") or preflight["diff_path"])
    if not diff_file.is_file():
        raise FileNotFoundError(f"Diff file referenced by preflight not found: {diff_file}")
    full_diff_text = diff_file.read_text(encoding="utf-8")
    changed_paths = _extract_changed_paths(full_diff_text)

    auto_approve = evaluate_auto_approve(
        score_result=score_result,
        pr_info=pr_info,
        current_head_sha=pr_info.head_sha,
        changed_paths=changed_paths,
        risk_level=risk_level,
        config=base_config.auto_approve,
        capabilities=capabilities,
        open_findings=updated_findings,
        strictness=base_config.strictness,
    )
    new_finding_ids = [
        v.finding_id for v in validated_verdicts if v.verdict == "CONFIRMED" and v.finding_id
    ]

    out_path = Path(args.out).resolve()
    payload = {
        "round": prior_state.round + 1,
        "mode": mode,
        "risk_level": risk_level,
        "strictness": base_config.strictness,
        "changed_paths": changed_paths,
        "findings": to_dict(updated_findings),
        "validated_verdicts": to_dict(validated_verdicts),
        "new_finding_ids": new_finding_ids,
        "prior_updates": prior_updates,
        "score_result": to_dict(score_result),
        "auto_approve": to_dict(auto_approve),
        "pass1_count": len(raw_pass1),
        "deduped_pass1_count": len(deduped_pass1),
    }
    _write_json(out_path, payload)
    _emit_json(
        {
            "out_path": str(out_path),
            "score": score_result.score,
            "new_finding_count": len(new_finding_ids),
            "should_approve": auto_approve.should_approve,
        }
    )
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    preflight_path = Path(args.preflight)
    preflight = _read_json(preflight_path)
    final_data = _read_json(Path(args.final))
    summary_text = read_text_file(args.summary_text)
    mermaid_diagram = read_text_file(args.mermaid_file) if args.mermaid_file else None

    pr_info = PRInfo.from_dict(preflight["pr_info"])
    pr_key = str(preflight.get("pr_key") or _pr_key(pr_info))
    checkout = ReviewCheckout.from_dict(preflight["checkout"])
    base_config = CSRConfig.from_dict(preflight["config"])
    prior_state = ReviewState.from_dict(preflight["prior_state"])
    round_num = int(final_data.get("round", prior_state.round + 1))

    findings = [
        TrackedFinding.from_dict(normalize_enum_fields(i, upper=("severity",), lower=("diff_scope", "status")))
        for i in final_data["findings"]
    ]
    score_result = ScoreResult.from_dict(final_data["score_result"])
    risk_level = str(final_data.get("risk_level", "HIGH"))
    full_diff_text: str | None = None
    full_diff_ref = preflight.get("full_diff_path")
    if isinstance(full_diff_ref, str) and full_diff_ref.strip() and Path(full_diff_ref).is_file():
        full_diff_text = read_text_file(full_diff_ref)

    raw_changed_paths = final_data.get("changed_paths")
    if isinstance(raw_changed_paths, list) and all(isinstance(p, str) for p in raw_changed_paths):
        changed_paths = list(raw_changed_paths)
    elif full_diff_text is not None:
        changed_paths = _extract_changed_paths(full_diff_text)
    else:
        raise ValueError(
            "Missing or invalid 'changed_paths' in final.json and no readable "
            "'full_diff_path' available in preflight.json."
        )

    if "new_finding_ids" in final_data:
        raw_new_ids = final_data["new_finding_ids"]
        if not isinstance(raw_new_ids, list):
            raise ValueError("Expected list for 'new_finding_ids' in final.json")
        new_finding_ids = {str(fid) for fid in raw_new_ids}
    else:
        new_finding_ids = {f.id for f in findings if f.round_introduced == round_num}

    raw_provider_override = args.provider if args.provider is not None else preflight.get("provider_override")
    if raw_provider_override is not None and not isinstance(raw_provider_override, str):
        raise ValueError("Expected string or null for 'provider_override' in preflight.json")
    adapter = _load_adapter_with_override(
        base_config.scm, checkout.repo_root, provider_override=raw_provider_override
    )
    capabilities = adapter.capabilities()

    round_history: dict[str, str] = {
        str(k): str(v) for k, v in prior_state.round_history.items() if str(v).strip()
    }
    if pr_info.head_sha.strip():
        round_history[str(round_num)] = pr_info.head_sha.strip()
    dismissed_ids = [f.id for f in findings if f.status.strip().lower() == "dismissed"]
    addressed_ids = [f.id for f in findings if f.status.strip().lower() == "addressed"]

    # Post inline comments only for newly confirmed in_diff findings to avoid duplicates across rounds.
    new_in_diff = [f for f in findings if f.id in new_finding_ids and f.diff_scope.strip().lower() == "in_diff"]
    inline_comments = render_inline_comments(
        new_in_diff, round_num, capabilities,
        commit_sha=pr_info.head_sha, round_history=round_history, strictness=base_config.strictness,
    )
    if full_diff_text:
        inline_comments = clamp_inline_comments_to_diff(
            inline_comments, extract_right_side_hunk_ranges(full_diff_text)
        )
    inline_comment_ids: list[str] = []
    if capabilities.supports_inline_comments and inline_comments:
        inline_comment_ids = adapter.post_inline_comments(pr_key, pr_info.head_sha, inline_comments)
        hydrate_inline_comment_urls(adapter, pr_key, new_in_diff)

    outside_findings = [f for f in findings if f.diff_scope.strip().lower() == "outside_diff"]
    outside_body = render_outside_diff_markdown(
        outside_findings, round_num, commit_sha=pr_info.head_sha,
        round_history=round_history, has_existing_comment=bool(prior_state.outside_diff_comment_id),
    )
    outside_comment_id: str | None = None
    if outside_body:
        existing_out = prior_state.outside_diff_comment_id if capabilities.supports_comment_edit else None
        outside_comment_id = adapter.post_pr_comment(pr_key, outside_body, existing_comment_id=existing_out)

    checked_slices: list[str] = []
    warnings = list(preflight.get("warnings") or [])
    slices_path = preflight_path.parent / "slices.json"
    if slices_path.is_file():
        slices_data = _read_json(slices_path)
        for sl in slices_data.get("slices", []):
            files_preview = ", ".join(str(p) for p in sl.get("files", []))
            checked_slices.append(f"{sl.get('slice_id', 'slice')}: {files_preview}")
        warnings.extend(str(w) for w in slices_data.get("warnings", []))

    total_count = len(findings)
    resolved_count = sum(
        1 for f in findings if f.status.strip().lower() not in OPEN_STATUSES
    )
    summary_body = render_summary_markdown(
        pr_info=pr_info,
        round_num=round_num,
        score_result=score_result,
        open_findings=findings,
        resolved_count=resolved_count,
        total_count=total_count,
        pr_summary_text=summary_text,
        checked_slices=checked_slices,
        mermaid_diagram=mermaid_diagram,
        capabilities=capabilities,
        warnings=warnings,
        dismissed_ids=dismissed_ids,
        addressed_ids=addressed_ids,
        round_history=round_history,
        all_findings=findings,
        strictness=base_config.strictness,
        risk_level=risk_level,
        preserve_summary_finding_ids=prior_state.summary_finding_ids,
    )
    summary_comment_id = adapter.post_pr_comment(
        pr_key,
        summary_body,
        existing_comment_id=(
            prior_state.summary_comment_id if capabilities.supports_comment_edit else None
        ),
    )

    # Re-fetch live PR state before auto-resolving threads or approving stale commits.
    latest_pr = adapter.get_pr(pr_key)
    head_unchanged = (
        latest_pr.state.strip().upper() == "OPEN"
        and latest_pr.head_sha.strip() == pr_info.head_sha.strip()
        and latest_pr.base_branch == pr_info.base_branch
    )
    resolved_thread_ids: list[str] = []
    if head_unchanged and base_config.auto_resolve_addressed and capabilities.supports_thread_resolution:
        resolved_thread_ids, resolve_warnings = resolve_addressed_threads(adapter, pr_key, findings)
        for msg in resolve_warnings:
            sys.stderr.write(f"warning: {msg}\n")
    viewer_login = safe_get_viewer_login(adapter)
    auto_approve_decision = evaluate_auto_approve(
        score_result=score_result,
        pr_info=latest_pr,
        current_head_sha=pr_info.head_sha,
        changed_paths=changed_paths,
        risk_level=risk_level,
        config=base_config.auto_approve,
        capabilities=capabilities,
        open_findings=findings,
        strictness=base_config.strictness,
        viewer_login=viewer_login,
    )
    if latest_pr.base_branch != pr_info.base_branch:
        auto_approve_decision = AutoApproveDecision(
            should_approve=False,
            reasons=[
                *auto_approve_decision.reasons,
                (
                    f"PR base branch changed from {pr_info.base_branch!r} "
                    f"to {latest_pr.base_branch!r} since review started"
                ),
            ],
        )

    approved = False
    if auto_approve_decision.should_approve:
        try:
            body = f"Auto-approved by code-swarm-review (score {score_result.score}/5, round {round_num})."
            adapter.approve_pr(pr_key, latest_pr.head_sha, body=body)
            approved = True
        except SCMError as exc:
            auto_approve_decision = AutoApproveDecision(
                should_approve=False,
                reasons=[*auto_approve_decision.reasons, f"approve_pr failed: {exc}"],
            )
            sys.stderr.write(f"warning: auto-approve skipped because approve_pr failed: {exc}\n")

    out_path = Path(args.out).resolve() if args.out else (preflight_path.parent / "publish.json")
    result = {
        "pr_key": pr_key,
        "round": round_num,
        "score": score_result.score,
        "summary_comment_id": summary_comment_id,
        "outside_diff_comment_id": outside_comment_id,
        "inline_comment_ids": inline_comment_ids,
        "resolved_thread_ids": resolved_thread_ids,
        "approved": approved,
        "auto_approve": to_dict(auto_approve_decision),
        "head_sha": pr_info.head_sha,
        "live_head_sha": latest_pr.head_sha,
    }
    _write_json(out_path, result)
    _emit_json(result)
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    preflight = _read_json(Path(args.preflight))
    checkout = ReviewCheckout.from_dict(preflight["checkout"])
    cleanup_checkout(checkout)
    _emit_json(
        {
            "cleaned": bool(checkout.is_temporary and not checkout.keep_worktree),
            "checkout_path": checkout.checkout_path,
            "graph_project_name": checkout.graph_project_name,
        }
    )
    return 0


def _harvest_pr_findings(pr: PRInfo, adapter: SCMAdapter) -> list[dict[str, Any]]:
    pr_key = _pr_key(pr)
    pr_comments = adapter.list_pr_comments(pr_key)
    threads = adapter.list_review_threads(pr_key)

    round_commits: dict[int, tuple[str, str]] = {}
    for comment in pr_comments:
        state_tag = parse_state_tag(comment.body)
        if state_tag is None:
            continue
        ts = comment.created_at.strip()
        for h_round, h_commit in (state_tag.get("history") or {}).items():
            h_rnd = int(h_round)
            prev_h = round_commits.get(h_rnd)
            if prev_h is None or is_newer_or_equal_timestamp(ts, prev_h[0]):
                round_commits[h_rnd] = (ts, str(h_commit))
        rnd = int(state_tag["round"])
        commit = str(state_tag["commit"])
        prev = round_commits.get(rnd)
        if prev is None or is_newer_or_equal_timestamp(ts, prev[0]):
            round_commits[rnd] = (ts, commit)

    dismiss_cmds_by_id: dict[str, list[dict[str, str]]] = {}

    def _collect_dismiss_cmds(comment: PRComment) -> None:
        if is_csr_metadata_comment(comment.body):
            return
        for fid, reason in parse_dismiss_commands(comment.body):
            dismiss_cmds_by_id.setdefault(fid, []).append(
                {
                    "finding_id": fid,
                    "reason": reason,
                    "author_login": comment.author_login,
                }
            )

    for comment in pr_comments:
        _collect_dismiss_cmds(comment)
    for thread in threads:
        for comment in thread.comments:
            _collect_dismiss_cmds(comment)

    diff_cache: dict[str | None, tuple[str, bool]] = {}

    def _get_adoption_diff(
        target_round: int,
        *,
        explicit_commit: str | None = None,
    ) -> tuple[str | None, str, bool]:
        if explicit_commit:
            reviewed_commit: str | None = explicit_commit
        elif target_round in round_commits:
            reviewed_commit = round_commits[target_round][1]
        else:
            reviewed_commit = None

        if reviewed_commit in diff_cache:
            diff_text, diff_fallback = diff_cache[reviewed_commit]
            return reviewed_commit, diff_text, diff_fallback

        pr_head_sha = pr.head_sha.strip()
        if reviewed_commit is not None and pr_head_sha:
            if reviewed_commit == pr_head_sha:
                diff_text = ""
                diff_fallback = False
            else:
                try:
                    diff_text = adapter.get_pr_diff(
                        pr_key, base_sha=reviewed_commit, head_sha=pr_head_sha
                    )
                    diff_fallback = False
                except (SCMError, ValueError):
                    diff_text = adapter.get_pr_diff(pr_key)
                    diff_fallback = True
        else:
            diff_text = adapter.get_pr_diff(pr_key)
            diff_fallback = True

        diff_cache[reviewed_commit] = (diff_text, diff_fallback)
        return reviewed_commit, diff_text, diff_fallback

    harvested: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _register(
        tag: dict[str, Any],
        root_comment: PRComment,
        thread: ReviewThread | None,
        *,
        allow_reactions: bool,
    ) -> None:
        finding_id = str(tag["id"])
        if finding_id in seen_ids:
            return
        seen_ids.add(finding_id)

        if thread is not None:
            file_path = thread.path or str(tag.get("file") or "")
            if (thread.start_line or 0) > 0 or (thread.line or 0) > 0:
                start_line = (
                    thread.start_line if thread.start_line is not None else (thread.line or 0)
                )
                end_line = thread.line if thread.line is not None else start_line
            else:
                start_line = int(tag.get("start_line") or 0)
                end_line = int(tag.get("end_line") or start_line)
            replies = [
                {
                    "id": c.id,
                    "author_login": c.author_login,
                    "body": c.body,
                    "created_at": c.created_at,
                }
                for c in thread.comments
                if c is not root_comment
                and (not root_comment.id or c.id != root_comment.id)
                and not is_csr_metadata_comment(c.body)
            ]
            is_resolved = thread.is_resolved
            is_outdated = thread.is_outdated
        else:
            file_path = str(tag.get("file") or "")
            start_line = int(tag.get("start_line") or 0)
            end_line = int(tag.get("end_line") or start_line)
            replies = []
            is_resolved = False
            is_outdated = False

        if allow_reactions:
            reactions_out = to_dict(root_comment.reactions)
            thumbs_up = sum(
                1
                for r in root_comment.reactions
                if r.content.strip().lower() in _THUMBS_UP_TOKENS
            )
            thumbs_down = sum(
                1
                for r in root_comment.reactions
                if r.content.strip().lower() in _THUMBS_DOWN_TOKENS
            )
        else:
            reactions_out = []
            thumbs_up = 0
            thumbs_down = 0

        explicit_commit = str(tag.get("commit") or "").strip() or None
        reviewed_commit, diff_text, diff_fallback = _get_adoption_diff(
            int(tag["round"]), explicit_commit=explicit_commit
        )
        adoption_evidence = compute_adoption_evidence(
            file_path, start_line, end_line, diff_text
        )

        harvested.append(
            {
                "pr_id": pr_key,
                "pr_number": pr.number,
                "pr_title": pr.title,
                "pr_url": pr.url,
                "pr_author_login": pr.author_login,
                "finding_id": finding_id,
                "fp": str(tag["fp"]),
                "severity": str(tag["severity"]),
                "category": str(tag["category"]),
                "diff_scope": str(tag["scope"]),
                "round": int(tag["round"]),
                "reviewed_commit": reviewed_commit,
                "diff_fallback": diff_fallback,
                "file": file_path,
                "start_line": start_line,
                "end_line": end_line,
                "is_resolved": is_resolved,
                "is_outdated": is_outdated,
                "comment_body": root_comment.body,
                "reactions": reactions_out,
                "thumbs_up": thumbs_up,
                "thumbs_down": thumbs_down,
                "replies": replies,
                "dismiss_commands": dismiss_cmds_by_id.get(finding_id, []),
                "adoption_evidence": adoption_evidence,
            }
        )

    # Scan review threads first so line numbers, reactions, and replies take precedence over folded summaries.
    for thread in threads:
        for comment in thread.comments:
            tags = parse_finding_tags(comment.body)
            single = len(tags) == 1
            for tag in tags:
                _register(tag, comment, thread, allow_reactions=single)

    for comment in pr_comments:
        tags = parse_finding_tags(comment.body)
        is_summary = parse_state_tag(comment.body) is not None
        allow_rx = len(tags) == 1 and not is_summary
        for tag in tags:
            _register(tag, comment, None, allow_reactions=allow_rx)

    return harvested


def _cmd_sync_fetch(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    date_str = (
        _validate_date_str(args.date)
        if args.date
        else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )
    since_iso, until_iso = _parse_tz_window(date_str, args.tz_offset)
    safe_branch = _sanitize_branch_filename(args.target_branch)

    config = load_config(repo_root, base_sha=None)
    adapter = _load_adapter_with_override(
        config.scm, repo_root, provider_override=args.provider
    )
    merged_prs = adapter.list_merged_prs(args.target_branch, since_iso, until_iso)

    all_findings: list[dict[str, Any]] = []
    for pr in merged_prs:
        all_findings.extend(_harvest_pr_findings(pr, adapter))

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (Path(repo_root) / ".csr" / "feedback" / f"{date_str}-{safe_branch}.json")
    )
    payload = {
        "date": date_str,
        "target_branch": args.target_branch,
        "since_iso": since_iso,
        "until_iso": until_iso,
        "pr_count": len(merged_prs),
        "prs": [to_dict(pr) for pr in merged_prs],
        "findings": all_findings,
    }
    _write_json(out_path, payload)
    _emit_json(
        {
            "out_path": str(out_path),
            "pr_count": len(merged_prs),
            "finding_count": len(all_findings),
        }
    )
    return 0


def _cmd_memory_update(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    date_str = _validate_date_str(args.date)
    safe_branch = _sanitize_branch_filename(args.target_branch)
    config = load_config(repo_root, base_sha=None)

    raw_classified = _read_json(Path(args.classified))
    if isinstance(raw_classified, list):
        raw_records = raw_classified
        pr_count_raw: int | None = None
    elif isinstance(raw_classified, dict) and isinstance(raw_classified.get("records"), list):
        raw_records = raw_classified["records"]
        pr_count_raw = (
            int(raw_classified["pr_count"])
            if raw_classified.get("pr_count") is not None
            else None
        )
    else:
        raise ValueError(
            f"Expected JSON array or {{'records': [...], 'pr_count': N}} in {args.classified}"
        )

    records = [FeedbackRecord.from_dict(normalize_enum_fields(i, upper=("severity", "outcome"))) for i in raw_records]
    pr_count = pr_count_raw if pr_count_raw is not None else len({r.pr_id for r in records})

    csr_dir = Path(repo_root) / ".csr"
    memory_path = csr_dir / "noise-memory.json"
    rules_path = csr_dir / "rules.md"
    reports_dir = csr_dir / "reports"
    report_path = reports_dir / f"{date_str}-{safe_branch}.md"
    commit_msg_path = reports_dir / f"{date_str}-{safe_branch}.commit-msg.txt"

    memory = load_noise_memory(str(memory_path))
    updated_memory, changed_patterns = update_noise_memory(
        memory, records, config.memory
    )
    save_noise_memory(updated_memory, str(memory_path))
    sync_auto_rules_md(str(rules_path), updated_memory)

    report_md, commit_msg = render_daily_digest(
        date_str=date_str,
        target_branch=args.target_branch,
        pr_count=pr_count,
        records=records,
        promoted=changed_patterns,
    )
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_md, encoding="utf-8")
    commit_msg_path.write_text(commit_msg, encoding="utf-8")

    _emit_json(
        {
            "memory_path": str(memory_path),
            "rules_path": str(rules_path),
            "report_path": str(report_path),
            "commit_msg_path": str(commit_msg_path),
            "changed_pattern_count": len(changed_patterns),
            "total_records": len(records),
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="code-swarm-review",
        description="Deterministic core CLI for code-swarm-review.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_preflight = subparsers.add_parser("preflight", help="Prepare PR review checkout and state.")
    p_preflight.add_argument("--pr", required=True, help="PR reference (number or ID).")
    p_preflight.add_argument("--repo-root", default=".", help="Main repository root directory.")
    p_preflight.add_argument("--full", action="store_true", help="Force full PR diff review.")
    p_preflight.add_argument("--keep-worktree", action="store_true", help="Keep temporary worktree on cleanup.")
    p_preflight.add_argument("--provider", default=None, help="Override SCM provider name.")
    p_preflight.add_argument("--trust-working-tree-plugin", action="store_true", help="Allow executing working-tree scm.plugin_module before base_sha verification.")
    p_preflight.add_argument("--intent-file", default=None, help="Optional UTF-8 file describing PR intent, goals, and non-goals.")
    p_preflight.add_argument("--out", default=None, help="Override preflight.json output path.")
    p_preflight.set_defaults(func=_cmd_preflight)

    p_slice = subparsers.add_parser("slice", help="Slice a unified diff deterministically.")
    p_slice.add_argument("--diff-file", required=True, help="Path to unified diff file.")
    p_slice.add_argument("--out", required=True, help="Output path for slices.json.")
    p_slice.add_argument("--graph-edges", default=None, help="JSON file of graph edges.")
    p_slice.add_argument("--allow-no-graph", action="store_true", help="Allow directory-proximity slicing when --graph-edges is unavailable.")
    p_slice.add_argument("--outlines", default=None, help="Optional JSON file of file outlines.")
    p_slice.add_argument("--repo-root", default=".", help="Repository root for config loading.")
    p_slice.add_argument("--base-sha", default=None, help="Base commit SHA for .csr/config.json and co-change history.")
    p_slice.add_argument("--no-co-change", action="store_true", help="Disable git co-change edge fusion.")
    p_slice.set_defaults(func=_cmd_slice)

    p_prep = subparsers.add_parser("prepare-pass2", help="Deterministically cluster cross-slice Pass 1 findings before Pass 2.")
    p_prep.add_argument("--pass1-dir", required=True, help="Directory of Pass 1 slice JSON files.")
    p_prep.add_argument("--out", required=True, help="Output path for clustered_pass1.json.")
    p_prep.add_argument("--preflight", default=None, help="Optional preflight.json to pre-pack source snippets and short-circuit check.")
    p_prep.add_argument("--context-lines", type=int, default=25, help="Context lines around each target range in pre-packed snippets.")
    p_prep.add_argument("--verdicts-out", default=None, help="Optional verdicts.json path to write automatically when can_skip_pass2 is true.")
    p_prep.set_defaults(func=_cmd_prepare_pass2)

    p_validate = subparsers.add_parser("validate-pass2", help="Apply Pass 2 filter-only verdicts and compute score.")
    p_validate.add_argument("--preflight", required=True, help="Path to preflight.json.")
    p_validate.add_argument("--pass1-dir", required=True, help="Directory of Pass 1 slice JSON files.")
    p_validate.add_argument("--verdicts", required=True, help="Path to Pass 2 verdicts JSON.")
    p_validate.add_argument("--clusters", default=None, help="Optional clustered_pass1.json from prepare-pass2.")
    p_validate.add_argument("--risk-level", required=True, choices=["LOW", "MEDIUM", "HIGH", "CRITICAL"], help="Assessed change risk level.")
    p_validate.add_argument("--out", required=True, help="Output path for final.json.")
    p_validate.set_defaults(func=_cmd_validate_pass2)

    p_publish = subparsers.add_parser("publish", help="Render and publish review comments and optional approval.")
    p_publish.add_argument("--preflight", required=True, help="Path to preflight.json.")
    p_publish.add_argument("--final", required=True, help="Path to final.json.")
    p_publish.add_argument("--summary-text", required=True, help="Path to summary prose file.")
    p_publish.add_argument("--mermaid-file", default=None, help="Optional Mermaid diagram file.")
    p_publish.add_argument("--provider", default=None, help="Override SCM provider name.")
    p_publish.add_argument("--out", default=None, help="Output path for publish.json.")
    p_publish.set_defaults(func=_cmd_publish)

    p_cleanup = subparsers.add_parser("cleanup", help="Clean up temporary review worktree.")
    p_cleanup.add_argument("--preflight", required=True, help="Path to preflight.json.")
    p_cleanup.set_defaults(func=_cmd_cleanup)

    p_sync = subparsers.add_parser("sync-fetch", help="Harvest merged PR feedback and adoption evidence.")
    p_sync.add_argument("--target-branch", required=True, help="Merged target branch name.")
    p_sync.add_argument("--date", default=None, help="Date YYYY-MM-DD (default: today UTC).")
    p_sync.add_argument("--tz-offset", default="Z", help="Timezone offset for the daily window ('Z' or '±HH:MM').")
    p_sync.add_argument("--provider", default=None, help="Override SCM provider name.")
    p_sync.add_argument("--repo-root", default=".", help="Repository root directory.")
    p_sync.add_argument("--out", default=None, help="Override output harvest JSON path.")
    p_sync.set_defaults(func=_cmd_sync_fetch)

    p_mem = subparsers.add_parser("memory-update", help="Update noise memory, rules.md, and daily feedback digest.")
    p_mem.add_argument("--classified", required=True, help="Path to classified feedback JSON.")
    p_mem.add_argument("--target-branch", required=True, help="Target branch name.")
    p_mem.add_argument("--date", required=True, help="Date YYYY-MM-DD.")
    p_mem.add_argument("--repo-root", default=".", help="Repository root directory.")
    p_mem.set_defaults(func=_cmd_memory_update)

    register_resolve_subcommands(subparsers)

    return parser


_NEG_TZ_OFFSET_ARG_RE = re.compile(r"\A-\d{1,2}:\d{2}\Z")


def _normalize_argv(argv: list[str] | None) -> list[str]:
    """Attach negative ``--tz-offset -HH:MM`` values so Python 3.10-3.12 argparse accepts them."""
    raw = list(sys.argv[1:] if argv is None else argv)
    normalized: list[str] = []
    idx = 0
    while idx < len(raw):
        arg = raw[idx]
        if arg == "--":
            normalized.extend(raw[idx:])
            break
        if (
            arg == "--tz-offset"
            and idx + 1 < len(raw)
            and _NEG_TZ_OFFSET_ARG_RE.fullmatch(raw[idx + 1])
        ):
            normalized.append(f"--tz-offset={raw[idx + 1]}")
            idx += 2
            continue
        normalized.append(arg)
        idx += 1
    return normalized


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(_normalize_argv(argv))
    try:
        return int(args.func(args))
    except (
        SCMError,
        ValueError,
        RuntimeError,
        FileNotFoundError,
        KeyError,
        TypeError,
        OSError,
        ImportError,
    ) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
