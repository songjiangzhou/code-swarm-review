"""CLI subcommands for fetching, reacting to, and resolving PR review comments."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from core.config import SCMConfig, load_config
from core.io_ops import read_json_file, write_json_file
from core.models import PRInfo, to_dict
from core.publish_ops import validate_bootstrap_plugin
from core.review_comments import (
    extract_review_items,
    format_comment_label_ref,
    format_degraded_vote_detail,
    validate_resolution_targets,
    validate_triage_decisions,
)
from core.scm import SCMAdapter, SCMError, load_adapter
from core.worktree import validate_pr_id


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _resolve_repo_root(repo_root: str) -> str:
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root does not exist: {repo_root}")
    return str(root)


def _pr_key(pr_info: PRInfo) -> str:
    return str(pr_info.number) if pr_info.number > 0 else pr_info.id


def _load_adapter(
    scm_config: SCMConfig,
    repo_root: str,
    provider_override: str | None = None,
) -> SCMAdapter:
    if provider_override:
        effective = replace(scm_config, provider=provider_override, plugin_module=None)
        return load_adapter(effective, repo_root)
    return load_adapter(scm_config, repo_root)


def _load_list_payload(
    path: Path,
    *,
    container_key: str,
    label: str,
) -> list[Any]:
    raw = read_json_file(path)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get(container_key), list):
        return list(raw[container_key])
    raise ValueError(
        f"Expected JSON array or {{'{container_key}': [...]}} in {label} ({path})"
    )


def _load_comments_manifest(path: Path) -> tuple[str, list[dict[str, Any]], str | None]:
    raw = read_json_file(path)
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in comments manifest: {path}")
    pr_key = str(raw.get("pr_key") or "").strip()
    if not pr_key:
        raise ValueError(f"Missing 'pr_key' in comments manifest: {path}")
    items = raw.get("items")
    if not isinstance(items, list):
        raise ValueError(f"Missing or invalid 'items' list in comments manifest: {path}")
    raw_provider = raw.get("provider_override")
    if raw_provider is not None and not isinstance(raw_provider, str):
        raise ValueError("Expected string or null for 'provider_override' in comments manifest")
    return pr_key, items, raw_provider


def _load_validated_adapter(
    repo_root: str,
    *,
    provider_override: str | None,
    trust_working_tree_plugin: bool,
) -> SCMAdapter:
    config = load_config(repo_root, base_sha=None)
    validate_bootstrap_plugin(
        repo_root,
        config,
        provider_override=provider_override,
        trust_working_tree_plugin=trust_working_tree_plugin,
    )
    return _load_adapter(config.scm, repo_root, provider_override=provider_override)


def _cmd_fetch_comments(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    adapter = _load_validated_adapter(
        repo_root,
        provider_override=args.provider,
        trust_working_tree_plugin=bool(args.trust_working_tree_plugin),
    )

    pr_info = adapter.get_pr(args.pr)
    pr_key = validate_pr_id(_pr_key(pr_info))
    pr_comments = adapter.list_pr_comments(pr_key)
    threads = adapter.list_review_threads(pr_key)
    items = extract_review_items(
        pr_info,
        pr_comments,
        threads,
        include_resolved=bool(args.include_resolved),
        csr_only=bool(args.csr_only),
    )

    unresolved_threads = sum(1 for t in threads if not t.is_resolved and t.comments)
    default_out = Path(repo_root) / ".csr" / "runs" / f"pr-{pr_key}" / "comments" / "comments.json"
    out_path = Path(args.out).resolve() if args.out else default_out

    payload: dict[str, Any] = {
        "pr_key": pr_key,
        "pr_info": to_dict(pr_info),
        "provider_override": args.provider,
        "capabilities": to_dict(adapter.capabilities()),
        "include_resolved": bool(args.include_resolved),
        "csr_only": bool(args.csr_only),
        "total_threads": len(threads),
        "unresolved_count": unresolved_threads,
        "items": items,
    }
    write_json_file(out_path, payload)
    _emit_json(
        {
            "out_path": str(out_path),
            "pr_key": pr_key,
            "pr_url": pr_info.url,
            "head_branch": pr_info.head_branch,
            "head_sha": pr_info.head_sha,
            "total_threads": len(threads),
            "unresolved_count": unresolved_threads,
            "items_count": len(items),
            "capabilities": to_dict(adapter.capabilities()),
        }
    )
    return 0


def _cmd_apply_reactions(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    comments_path = Path(args.comments)
    pr_key, items, manifest_provider = _load_comments_manifest(comments_path)
    raw_decisions = _load_list_payload(
        Path(args.decisions), container_key="decisions", label="decisions"
    )
    decisions = validate_triage_decisions(items, raw_decisions)

    effective_provider = args.provider if args.provider is not None else manifest_provider
    adapter = _load_validated_adapter(
        repo_root,
        provider_override=effective_provider,
        trust_working_tree_plugin=bool(args.trust_working_tree_plugin),
    )
    caps = adapter.capabilities()

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (comments_path.resolve().parent / "reactions.json")
    )
    results: list[dict[str, Any]] = []
    up_count = 0
    down_count = 0
    degraded_count = 0
    reply_count = 0

    for dec in decisions:
        vote = str(dec["vote"])
        reaction_token = "+1" if vote == "up" else "-1"
        kind = str(dec["kind"])
        thread_id = dec.get("thread_id")
        comment_id = dec.get("comment_id")
        shared_comment = bool(dec.get("shared_comment", False))
        reason = str(dec.get("reason") or "")
        explicit_reply = dec.get("reply_body")
        csr_finding = dec.get("csr_finding")
        label_ref = format_comment_label_ref(dec)
        degraded = False
        replied = False
        reply_id: str | None = None

        try:
            can_react = (
                caps.supports_reactions
                and not shared_comment
                and isinstance(comment_id, str)
                and bool(comment_id.strip())
            )
            if can_react:
                adapter.add_comment_reaction(
                    pr_key,
                    str(comment_id),
                    reaction_token,
                    is_review_comment=(kind == "review_thread"),
                )
                if isinstance(explicit_reply, str) and explicit_reply:
                    if isinstance(thread_id, str) and thread_id and caps.supports_inline_comments:
                        reply_id = adapter.reply_review_thread(pr_key, thread_id, explicit_reply)
                    else:
                        reply_id = adapter.post_pr_comment(
                            pr_key, f"[{label_ref}]\n{explicit_reply}"
                        )
                    replied = True
                    reply_count += 1
            else:
                degraded = True
                label = "👍 采纳" if vote == "up" else "👎 不采纳"
                detail = format_degraded_vote_detail(vote, explicit_reply, reason, csr_finding)
                if (
                    not shared_comment
                    and isinstance(thread_id, str)
                    and thread_id
                    and caps.supports_inline_comments
                ):
                    body = f"[{label}]\n{detail}" if detail else f"[{label}]"
                    reply_id = adapter.reply_review_thread(pr_key, thread_id, body)
                else:
                    prefix = f"[{label_ref}] [{label}]"
                    body = f"{prefix}\n{detail}" if detail else prefix
                    reply_id = adapter.post_pr_comment(pr_key, body)
                degraded_count += 1
                replied = True
                reply_count += 1
        except SCMError as exc:
            write_json_file(
                out_path,
                {
                    "pr_key": pr_key,
                    "partial": True,
                    "failed_item_id": dec["item_id"],
                    "error": str(exc),
                    "applied_count": len(results),
                    "up_count": up_count,
                    "down_count": down_count,
                    "degraded_count": degraded_count,
                    "reply_count": reply_count,
                    "results": results,
                },
            )
            raise SCMError(
                f"Partial failure in apply-reactions after {len(results)} item(s) "
                f"on {dec['item_id']} (partial state saved to {out_path}): {exc}"
            ) from exc

        if vote == "up":
            up_count += 1
        else:
            down_count += 1
        results.append(
            {
                "item_id": dec["item_id"],
                "thread_id": thread_id,
                "comment_id": comment_id,
                "vote": vote,
                "reaction": reaction_token,
                "degraded": degraded,
                "replied": replied,
                "reply_id": reply_id,
            }
        )

    payload: dict[str, Any] = {
        "pr_key": pr_key,
        "partial": False,
        "applied_count": len(results),
        "up_count": up_count,
        "down_count": down_count,
        "degraded_count": degraded_count,
        "reply_count": reply_count,
        "results": results,
    }
    write_json_file(out_path, payload)
    _emit_json(
        {
            "out_path": str(out_path),
            "pr_key": pr_key,
            "applied_count": len(results),
            "up_count": up_count,
            "down_count": down_count,
            "degraded_count": degraded_count,
            "reply_count": reply_count,
        }
    )
    return 0


def _cmd_resolve_comments(args: argparse.Namespace) -> int:
    repo_root = _resolve_repo_root(args.repo_root)
    comments_path = Path(args.comments)
    pr_key, items, manifest_provider = _load_comments_manifest(comments_path)
    raw_decisions = _load_list_payload(
        Path(args.decisions), container_key="decisions", label="decisions"
    )
    decisions = validate_triage_decisions(items, raw_decisions)
    raw_resolutions = _load_list_payload(
        Path(args.resolutions), container_key="resolved", label="resolutions"
    )
    approved, skipped_already_resolved, rejected = validate_resolution_targets(
        items, decisions, raw_resolutions
    )

    # Fail-closed before mutating any remote thread if any requested target is invalid or not upvoted.
    if rejected:
        details = ", ".join(f"{r['item_id']} ({r['reason']})" for r in rejected)
        raise ValueError(
            f"Refusing to resolve non-upvoted or unknown review items (fail-closed): {details}"
        )

    effective_provider = args.provider if args.provider is not None else manifest_provider
    adapter = _load_validated_adapter(
        repo_root,
        provider_override=effective_provider,
        trust_working_tree_plugin=bool(args.trust_working_tree_plugin),
    )
    caps = adapter.capabilities()

    # Refresh live remote thread resolution state to preserve true idempotency across retries.
    if any(isinstance(t.get("thread_id"), str) and t["thread_id"] for t in approved):
        live_resolved_ids = {
            t.id for t in adapter.list_review_threads(pr_key) if t.is_resolved
        }
        still_open: list[dict[str, Any]] = []
        for target in approved:
            tid = target.get("thread_id")
            if isinstance(tid, str) and tid in live_resolved_ids:
                skipped_already_resolved.append({**target, "reason": "already_resolved"})
            else:
                still_open.append(target)
        approved = still_open

    out_path = (
        Path(args.out).resolve()
        if args.out
        else (comments_path.resolve().parent / "resolve-result.json")
    )
    resolved_results: list[dict[str, Any]] = []
    degraded_count = 0

    for target in approved:
        thread_id = target.get("thread_id")
        reply_body = target.get("reply_body")
        label_ref = format_comment_label_ref(target)
        reply_id: str | None = None
        degraded = False

        try:
            if isinstance(reply_body, str) and reply_body:
                if isinstance(thread_id, str) and thread_id and caps.supports_inline_comments:
                    reply_id = adapter.reply_review_thread(pr_key, thread_id, reply_body)
                else:
                    reply_id = adapter.post_pr_comment(
                        pr_key, f"[{label_ref}]\n{reply_body}"
                    )

            if caps.supports_thread_resolution and isinstance(thread_id, str) and thread_id:
                adapter.resolve_review_thread(pr_key, thread_id)
            else:
                degraded = True
                if reply_id is None:
                    fallback_msg = "已按点赞意见完成修复并验证通过。"
                    if isinstance(thread_id, str) and thread_id and caps.supports_inline_comments:
                        reply_id = adapter.reply_review_thread(pr_key, thread_id, fallback_msg)
                    else:
                        reply_id = adapter.post_pr_comment(
                            pr_key, f"[{label_ref}]\n{fallback_msg}"
                        )
                degraded_count += 1
        except SCMError as exc:
            write_json_file(
                out_path,
                {
                    "pr_key": pr_key,
                    "partial": True,
                    "failed_item_id": target["item_id"],
                    "error": str(exc),
                    "resolved_count": len(resolved_results),
                    "skipped_count": len(skipped_already_resolved),
                    "degraded_count": degraded_count,
                    "resolved": resolved_results,
                    "skipped_already_resolved": skipped_already_resolved,
                },
            )
            raise SCMError(
                f"Partial failure in resolve-comments after {len(resolved_results)} item(s) "
                f"on {target['item_id']} (partial state saved to {out_path}): {exc}"
            ) from exc

        resolved_results.append(
            {
                "item_id": target["item_id"],
                "thread_id": thread_id,
                "comment_id": target.get("comment_id"),
                "resolved": True,
                "degraded": degraded,
                "reply_id": reply_id,
            }
        )

    payload: dict[str, Any] = {
        "pr_key": pr_key,
        "partial": False,
        "resolved_count": len(resolved_results),
        "skipped_count": len(skipped_already_resolved),
        "degraded_count": degraded_count,
        "resolved": resolved_results,
        "skipped_already_resolved": skipped_already_resolved,
    }
    write_json_file(out_path, payload)
    _emit_json(
        {
            "out_path": str(out_path),
            "pr_key": pr_key,
            "resolved_count": len(resolved_results),
            "skipped_count": len(skipped_already_resolved),
            "degraded_count": degraded_count,
        }
    )
    return 0


def _add_common_resolve_args(parser: argparse.ArgumentParser, out_label: str) -> None:
    parser.add_argument("--repo-root", default=".", help="Repository root directory.")
    parser.add_argument("--provider", default=None, help="Override SCM provider name.")
    parser.add_argument(
        "--trust-working-tree-plugin",
        action="store_true",
        help="Allow loading scm.plugin_module/options differing from default branch.",
    )
    parser.add_argument("--out", default=None, help=f"Override {out_label} output path.")


def register_resolve_subcommands(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register PR comment triage, reaction, and resolution CLI subcommands."""
    p_fetch = subparsers.add_parser(
        "fetch-comments",
        help="Fetch actionable PR review comments and thread metadata.",
    )
    p_fetch.add_argument("--pr", required=True, help="PR reference (number, ID, or URL).")
    p_fetch.add_argument(
        "--include-resolved",
        action="store_true",
        help="Include already resolved review threads in output.",
    )
    p_fetch.add_argument(
        "--csr-only",
        action="store_true",
        help="Only include review comments generated by code-swarm-review.",
    )
    _add_common_resolve_args(p_fetch, "comments.json")
    p_fetch.set_defaults(func=_cmd_fetch_comments)

    p_react = subparsers.add_parser(
        "apply-reactions",
        help="Apply thumbs-up (+1) and thumbs-down (-1) reactions from triage decisions.",
    )
    p_react.add_argument("--comments", required=True, help="Path to comments.json manifest.")
    p_react.add_argument("--decisions", required=True, help="Path to triage decisions JSON.")
    _add_common_resolve_args(p_react, "reactions.json")
    p_react.set_defaults(func=_cmd_apply_reactions)

    p_resolve = subparsers.add_parser(
        "resolve-comments",
        help="Resolve review threads that were upvoted and fixed (fail-closed on downvoted items).",
    )
    p_resolve.add_argument("--comments", required=True, help="Path to comments.json manifest.")
    p_resolve.add_argument("--decisions", required=True, help="Path to triage decisions JSON.")
    p_resolve.add_argument("--resolutions", required=True, help="Path to resolved items JSON.")
    _add_common_resolve_args(p_resolve, "resolve-result.json")
    p_resolve.set_defaults(func=_cmd_resolve_comments)
