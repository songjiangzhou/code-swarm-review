"""Pure deterministic extraction, triage validation, and resolution guards for PR review comments."""

from __future__ import annotations

from typing import Any, Literal

from core.fingerprints import (
    has_outside_diff_tag,
    is_csr_metadata_comment,
    parse_dismiss_commands,
    parse_finding_tags,
    parse_state_tag,
)
from core.models import PRComment, PRInfo, ReviewThread, to_dict
from core.state import is_newer_or_equal_timestamp

VoteKind = Literal["up", "down"]

_THUMBS_UP_TOKENS: frozenset[str] = frozenset({"+1", "thumbs_up", "up", "👍"})
_THUMBS_DOWN_TOKENS: frozenset[str] = frozenset({"-1", "thumbs_down", "down", "👎"})


def normalize_vote(raw_vote: str) -> VoteKind:
    """Normalize vote aliases to canonical ``'up'`` or ``'down'``."""
    if not isinstance(raw_vote, str) or not raw_vote.strip():
        raise ValueError(f"Invalid vote {raw_vote!r}; expected 'up' or 'down'")
    token = raw_vote.strip().lower()
    if token in _THUMBS_UP_TOKENS:
        return "up"
    if token in _THUMBS_DOWN_TOKENS:
        return "down"
    raise ValueError(f"Invalid vote {raw_vote!r}; expected 'up' or 'down'")


def format_comment_label_ref(entry: dict[str, Any]) -> str:
    """Return canonical finding ID when present, falling back to local ``item_id``."""
    csr_finding = entry.get("csr_finding")
    if isinstance(csr_finding, dict) and csr_finding.get("finding_id"):
        return str(csr_finding["finding_id"])
    return str(entry["item_id"])


def format_dismiss_reply_body(
    explicit_reply: str | None, reason: str, csr_finding: Any
) -> str:
    """Format explicit text dismissal reply, emitting ``dismiss <ID>: <reason>`` for CSR items.

    Rejects replies whose parsed ``dismiss <ID>: <reason>`` commands target any finding ID
    other than this item's own CSR finding ID, and forbids dismiss commands on non-CSR items.
    """
    detail = (explicit_reply or reason or "").strip()
    fid = ""
    if isinstance(csr_finding, dict):
        fid = str(csr_finding.get("finding_id") or "").strip()

    if fid:
        if detail and any(
            cmd_fid.upper() == fid.upper() for cmd_fid, _ in parse_dismiss_commands(detail)
        ):
            body = detail
        else:
            single_line = " ".join(detail.splitlines()).strip()
            body = f"dismiss {fid}: {single_line}" if single_line else f"dismiss {fid}: 作者标记不采纳"
        foreign_ids = sorted(
            {cmd_fid for cmd_fid, _ in parse_dismiss_commands(body) if cmd_fid.upper() != fid.upper()}
        )
        if foreign_ids:
            raise ValueError(
                f"Dismiss reply for {fid} must not include dismiss commands for other findings: "
                f"{', '.join(foreign_ids)}"
            )
        return body

    body = detail or "作者标记不采纳"
    embedded_ids = sorted({cmd_fid for cmd_fid, _ in parse_dismiss_commands(body)})
    if embedded_ids:
        raise ValueError(
            "Dismiss reply for non-CSR review item must not include CSR dismiss commands: "
            f"{', '.join(embedded_ids)}"
        )
    return body


def _count_reactions(comment: PRComment) -> tuple[int, int, list[dict[str, Any]]]:
    thumbs_up = sum(
        1 for r in comment.reactions if r.content.strip().lower() in _THUMBS_UP_TOKENS
    )
    thumbs_down = sum(
        1 for r in comment.reactions if r.content.strip().lower() in _THUMBS_DOWN_TOKENS
    )
    return thumbs_up, thumbs_down, to_dict(comment.reactions)


def _csr_tag_payload(tag: dict[str, Any]) -> dict[str, Any]:
    return {
        "finding_id": str(tag["id"]),
        "fp": str(tag["fp"]),
        "severity": str(tag["severity"]),
        "category": str(tag["category"]),
        "diff_scope": str(tag["scope"]),
        "round": int(tag["round"]),
    }


def _is_newer_pr_comment(
    cand_ts: str,
    cand_round: int,
    cand_id: str,
    prev_ts: str,
    prev_round: int,
    prev_id: str,
) -> bool:
    """Total order preferring chronologically newer PR comments independent of input order."""
    if cand_ts != prev_ts:
        if cand_ts and not prev_ts:
            return True
        if prev_ts and not cand_ts:
            return False
        cand_ge_prev = is_newer_or_equal_timestamp(cand_ts, prev_ts)
        prev_ge_cand = is_newer_or_equal_timestamp(prev_ts, cand_ts)
        if cand_ge_prev != prev_ge_cand:
            return cand_ge_prev
    if cand_round != prev_round:
        return cand_round > prev_round
    return cand_id > prev_id


def extract_review_items(
    pr_info: PRInfo,
    pr_comments: list[PRComment],
    threads: list[ReviewThread],
    *,
    include_resolved: bool = False,
    csr_only: bool = False,
) -> list[dict[str, Any]]:
    """Extract deterministically sorted actionable PR review comment items."""
    del pr_info  # Reserved for future author/context enrichment without breaking signature.
    raw_items: list[dict[str, Any]] = []
    seen_finding_ids: set[str] = set()

    best_state: dict[str, Any] | None = None
    best_state_ts = ""
    for comment in pr_comments:
        state_tag = parse_state_tag(comment.body)
        if state_tag is None:
            continue
        cand_round = int(state_tag["round"])
        cand_ts = comment.created_at.strip()
        if (
            best_state is None
            or cand_round > int(best_state["round"])
            or (
                cand_round == int(best_state["round"])
                and is_newer_or_equal_timestamp(cand_ts, best_state_ts)
            )
        ):
            best_state = state_tag
            best_state_ts = cand_ts
    open_ids_from_state: set[str] | None = (
        set(best_state["open_ids"]) if best_state is not None else None
    )

    for thread in threads:
        if not thread.comments:
            continue
        if thread.is_resolved and not include_resolved:
            for c in thread.comments:
                for tag in parse_finding_tags(c.body):
                    seen_finding_ids.add(str(tag["id"]))
            continue

        root = thread.comments[0]
        tags = parse_finding_tags(root.body)
        csr_finding = _csr_tag_payload(tags[0]) if tags else None
        for tag in tags:
            seen_finding_ids.add(str(tag["id"]))

        if csr_only and csr_finding is None:
            continue

        file_path = thread.path or (str(tags[0].get("file") or "") if tags else "")
        if thread.start_line is not None or thread.line is not None:
            start_line = thread.start_line if thread.start_line is not None else (thread.line or 0)
            end_line = thread.line if thread.line is not None else start_line
        elif tags:
            start_line = int(tags[0].get("start_line") or 0)
            end_line = int(tags[0].get("end_line") or start_line)
        else:
            start_line = 0
            end_line = 0

        thumbs_up, thumbs_down, reactions_out = _count_reactions(root)
        replies = [
            {
                "id": c.id,
                "author_login": c.author_login,
                "body": c.body,
                "created_at": c.created_at,
            }
            for c in thread.comments[1:]
            if not is_csr_metadata_comment(c.body)
        ]

        raw_items.append(
            {
                "kind": "review_thread",
                "thread_id": thread.id,
                "comment_id": root.id,
                "shared_comment": len(tags) > 1,
                "file": file_path,
                "start_line": start_line,
                "line": end_line,
                "is_resolved": bool(thread.is_resolved),
                "is_outdated": bool(thread.is_outdated),
                "author_login": root.author_login,
                "body": root.body,
                "url": root.url,
                "created_at": root.created_at,
                "thumbs_up": thumbs_up,
                "thumbs_down": thumbs_down,
                "existing_reactions": reactions_out,
                "replies": replies,
                "csr_finding": csr_finding,
            }
        )

    best_pr_items: dict[str, tuple[str, int, str, dict[str, Any]]] = {}
    for comment in pr_comments:
        state_tag = parse_state_tag(comment.body)
        has_state = state_tag is not None
        is_container = has_state or has_outside_diff_tag(comment.body)
        tags = parse_finding_tags(comment.body)
        if not tags:
            continue
        shared_comment = len(tags) > 1 or is_container
        thumbs_up, thumbs_down, reactions_out = (
            _count_reactions(comment) if not shared_comment else (0, 0, [])
        )
        cand_ts = comment.created_at.strip()
        state_round = int(state_tag["round"]) if state_tag is not None else -1
        for tag in tags:
            fid = str(tag["id"])
            if fid in seen_finding_ids:
                continue
            is_resolved = (
                open_ids_from_state is not None and fid not in open_ids_from_state
            )
            if is_resolved and not include_resolved:
                continue
            cand_round = state_round if state_round >= 0 else int(tag["round"])
            prev = best_pr_items.get(fid)
            if prev is not None and not _is_newer_pr_comment(
                cand_ts, cand_round, comment.id, prev[0], prev[1], prev[2]
            ):
                continue
            start_line = int(tag.get("start_line") or 0)
            end_line = int(tag.get("end_line") or start_line)
            best_pr_items[fid] = (
                cand_ts,
                cand_round,
                comment.id,
                {
                    "kind": "pr_comment",
                    "thread_id": None,
                    "comment_id": comment.id,
                    "shared_comment": shared_comment,
                    "file": str(tag.get("file") or ""),
                    "start_line": start_line,
                    "line": end_line,
                    "is_resolved": is_resolved,
                    "is_outdated": False,
                    "author_login": comment.author_login,
                    "body": comment.body,
                    "url": comment.url,
                    "created_at": comment.created_at,
                    "thumbs_up": thumbs_up,
                    "thumbs_down": thumbs_down,
                    "existing_reactions": reactions_out,
                    "replies": [],
                    "csr_finding": _csr_tag_payload(tag),
                },
            )

    raw_items.extend(entry[3] for entry in best_pr_items.values())

    raw_items.sort(
        key=lambda item: (
            str(item["file"]),
            int(item["start_line"]),
            int(item["line"]),
            str(item["thread_id"] or ""),
            str(item["comment_id"] or ""),
        )
    )

    numbered: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items, start=1):
        numbered.append({"item_id": f"T-{idx:03d}", **item})
    return numbered


def validate_triage_decisions(
    items: list[dict[str, Any]],
    raw_decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Validate triage decisions and bind authoritative thread/comment IDs from ``items``."""
    item_by_id = {str(it["item_id"]): it for it in items if isinstance(it, dict) and "item_id" in it}
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []

    for idx, entry in enumerate(raw_decisions):
        if not isinstance(entry, dict):
            raise ValueError(f"Expected decision object at index {idx}, got {type(entry).__name__}")
        raw_id = entry.get("item_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError(f"Missing or invalid 'item_id' in decision at index {idx}")
        item_id = raw_id.strip()
        if item_id in seen_ids:
            raise ValueError(f"Duplicate triage decision for item_id {item_id!r}")
        if item_id not in item_by_id:
            raise ValueError(f"Unknown item_id {item_id!r} in triage decisions")
        seen_ids.add(item_id)

        raw_vote = entry.get("vote")
        if not isinstance(raw_vote, str):
            raise ValueError(f"Missing or invalid 'vote' for item_id {item_id!r}")
        vote = normalize_vote(raw_vote)

        reason_val = entry.get("reason", "")
        if reason_val is None:
            reason_val = ""
        if not isinstance(reason_val, str):
            raise ValueError(f"Expected string 'reason' for item_id {item_id!r}")

        reply_val = entry.get("reply_body")
        if reply_val is not None and not isinstance(reply_val, str):
            raise ValueError(f"Expected string or null 'reply_body' for item_id {item_id!r}")
        reply_body = reply_val.strip() if isinstance(reply_val, str) and reply_val.strip() else None

        source = item_by_id[item_id]
        validated.append(
            {
                "item_id": item_id,
                "kind": str(source.get("kind") or "review_thread"),
                "thread_id": source.get("thread_id"),
                "comment_id": source.get("comment_id"),
                "shared_comment": bool(source.get("shared_comment", False)),
                "file": str(source.get("file") or ""),
                "start_line": int(source.get("start_line") or 0),
                "line": int(source.get("line") or 0),
                "vote": vote,
                "reason": reason_val.strip(),
                "reply_body": reply_body,
                "csr_finding": source.get("csr_finding"),
            }
        )

    return validated


def validate_resolution_targets(
    items: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    raw_resolutions: list[dict[str, Any] | str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition requested resolutions into ``(approved, skipped_already_resolved, rejected)``.

    Hard invariant: only items explicitly voted ``'up'`` in ``decisions`` and currently
    unresolved may appear in ``approved``. Downvoted, unvoted, or unknown items are
    placed in ``rejected``.
    """
    item_by_id = {str(it["item_id"]): it for it in items if isinstance(it, dict) and "item_id" in it}
    vote_by_id: dict[str, VoteKind] = {}
    for dec in decisions:
        if not isinstance(dec, dict):
            continue
        iid = str(dec.get("item_id") or "").strip()
        raw_vote = dec.get("vote")
        if iid and isinstance(raw_vote, str):
            vote_by_id[iid] = normalize_vote(raw_vote)

    approved: list[dict[str, Any]] = []
    skipped_already_resolved: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, raw_entry in enumerate(raw_resolutions):
        if isinstance(raw_entry, str):
            item_id = raw_entry.strip()
            reply_body: str | None = None
        elif isinstance(raw_entry, dict):
            raw_id = raw_entry.get("item_id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"Missing or invalid 'item_id' in resolution entry at index {idx}")
            item_id = raw_id.strip()
            raw_reply = raw_entry.get("reply_body")
            if raw_reply is not None and not isinstance(raw_reply, str):
                raise ValueError(f"Expected string or null 'reply_body' for resolution {item_id!r}")
            reply_body = (
                raw_reply.strip() if isinstance(raw_reply, str) and raw_reply.strip() else None
            )
        else:
            raise ValueError(
                f"Expected string or object in resolution list at index {idx}, "
                f"got {type(raw_entry).__name__}"
            )

        if not item_id:
            raise ValueError(f"Empty item_id in resolution entry at index {idx}")
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)

        source = item_by_id.get(item_id)
        if source is None:
            rejected.append({"item_id": item_id, "reason": "unknown_item_id"})
            continue

        vote = vote_by_id.get(item_id)
        if vote != "up":
            rejected.append(
                {
                    "item_id": item_id,
                    "reason": "not_upvoted",
                    "vote": vote,
                }
            )
            continue

        target = {
            "item_id": item_id,
            "kind": str(source.get("kind") or "review_thread"),
            "thread_id": source.get("thread_id"),
            "comment_id": source.get("comment_id"),
            "file": str(source.get("file") or ""),
            "start_line": int(source.get("start_line") or 0),
            "line": int(source.get("line") or 0),
            "reply_body": reply_body,
            "csr_finding": source.get("csr_finding"),
        }
        if bool(source.get("is_resolved", False)):
            skipped_already_resolved.append(
                {**target, "reason": "already_resolved"}
            )
            continue

        approved.append(target)

    return approved, skipped_already_resolved, rejected
