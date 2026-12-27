"""Online PR state synchronization, tiered dismissal authority, and Pass 2 gating."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from core.fingerprints import (
    has_outside_diff_tag,
    is_csr_metadata_comment,
    parse_dismiss_commands,
    parse_finding_tags,
    parse_state_tag,
)
from core.models import (
    Pass1Finding,
    Pass2Verdict,
    PRComment,
    PRInfo,
    ReviewState,
    ReviewThread,
    TrackedFinding,
)
from core.pass2_ops import (
    apply_suggested_fix_refinement,
    collect_merged_related_locations,
    effective_candidate_fp,
    expand_clustered_verdicts,
    is_incremental_contract_break_p1,
    merge_related_locations,
    norm_dedup_category,
    norm_dedup_file,
    parse_related_locations_payload,
    severity_rank,
)

OPEN_STATUSES: frozenset[str] = frozenset({"open", "still_open", "author_disputed_p0"})
_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
_FINDING_ID_NUM_RE = re.compile(r"^F-(\d+)$", re.IGNORECASE)
_THUMBS_DOWN_TOKENS: frozenset[str] = frozenset({"-1", "thumbs_down"})
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_NON_REJECTION_REPLY_RE = re.compile(
    r"^\s*(?:(?:(?:thanks|thank\s+you|thx|good\s+catch|great\s+catch|nice\s+catch|"
    r"ack|acknowledged|ok|okay|sure|got\s+it|makes\s+sense|fair\s+point|sgtm|yep|yes)"
    r"[,!.:;\s]+)?"
    r"(?:i['’]?(?:ll|\s+will)\s+)?"
    r"(?:fix(?:ed|ing)?|will\s+fix|done|addressed|updated|pushed|resolved|"
    r"will\s+check|checking|will\s+look\s+into|looking\s+into|taking\s+a\s+look|"
    r"investigating|can\s+you\s+clarify|could\s+you\s+clarify|please\s+clarify|"
    r"what\s+do\s+you\s+mean)\b|"
    r"(?:\[[^\]]+\]\s*)*\[👍\s*采纳\]|"
    r"(?:(?:收到|好的|感谢|谢谢)[，,！!。.\s]*)?(?:已|将|会|马上|稍后)(?:按点赞意见|修复|修改|解决|处理|补充|更新|调整|采纳|完成|提交|推送|验证)|"
    r"(?:同意|采纳)(?:修改|采纳|建议)?(?:[，,！!。.\s]*$|[，,！!。.\s]+(?:已|将|会|马上|稍后)))",
    re.IGNORECASE,
)


def _strip_blockquote_lines(text: str) -> str:
    kept = [
        line
        for line in text.splitlines()
        if not line.lstrip(" \t").startswith(">")
    ]
    return "\n".join(kept).strip()


def _is_non_rejection_reply(text: str) -> bool:
    return bool(_NON_REJECTION_REPLY_RE.match(text))


@dataclass
class _FindingRecord:
    finding: TrackedFinding
    thread: ReviewThread | None
    root_comment: PRComment | None


@dataclass
class _DismissCommand:
    actor_login: str
    reason: str
    is_author: bool
    is_verified_non_author: bool


def _is_author(actor_login: str, pr_author_login: str) -> bool:
    actor = actor_login.strip().lower()
    author = pr_author_login.strip().lower()
    return bool(actor and author and actor == author)


def _is_verified_non_author(actor_login: str, pr_author_login: str) -> bool:
    actor = actor_login.strip().lower()
    author = pr_author_login.strip().lower()
    return bool(actor and author and actor != author)


def _is_thumbs_down(content: str) -> bool:
    return content.strip().lower() in _THUMBS_DOWN_TOKENS


def _extract_title_from_body(body: str, fallback: str) -> str:
    stripped = _HTML_COMMENT_RE.sub("", body)
    for line in stripped.splitlines():
        text = line.strip()
        if text:
            return text[:120]
    return fallback


def _finding_sort_key(finding_id: str) -> tuple[int, int, str]:
    match = _FINDING_ID_NUM_RE.match(finding_id.strip())
    if match:
        return (0, int(match.group(1)), finding_id)
    return (1, 0, finding_id)


def _parse_iso_timestamp(ts: str) -> datetime | None:
    cleaned = ts.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_newer_or_equal_timestamp(candidate_ts: str, current_ts: str) -> bool:
    """Return True if candidate_ts is chronologically newer than or equal to current_ts."""
    cand = candidate_ts.strip()
    curr = current_ts.strip()
    if not curr:
        return True
    if not cand:
        return False
    cand_dt = _parse_iso_timestamp(cand)
    curr_dt = _parse_iso_timestamp(curr)
    if cand_dt is not None and curr_dt is not None:
        return cand_dt >= curr_dt
    return cand >= curr


def _should_replace_comment(
    candidate_ts: str,
    best_ts: str,
) -> bool:
    return is_newer_or_equal_timestamp(candidate_ts, best_ts)


def _apply_dismissal_rules(
    record: _FindingRecord,
    commands: list[_DismissCommand],
    pr_author_login: str,
) -> None:
    finding = record.finding
    is_addressed = finding.status == "addressed"
    if finding.status not in OPEN_STATUSES and not is_addressed:
        return

    severity = finding.severity.upper()
    thread = record.thread
    root_comment = record.root_comment

    author_cmds = [cmd for cmd in commands if cmd.is_author]
    non_author_cmds = [cmd for cmd in commands if cmd.is_verified_non_author]

    author_thumbs_down = False
    non_author_thumbs_down: list[str] = []
    thumbs_down_logins: list[str] = []
    any_thumbs_down: list[str] = []
    author_replies: list[str] = []
    replies_by_login: dict[str, list[str]] = {}

    if thread is not None and root_comment is not None:
        for reaction in root_comment.reactions:
            if not _is_thumbs_down(reaction.content):
                continue
            login = reaction.user_login.strip()
            any_thumbs_down.append(login or "unknown")
            if login:
                thumbs_down_logins.append(login.lower())
            if _is_author(login, pr_author_login):
                author_thumbs_down = True
            elif _is_verified_non_author(login, pr_author_login):
                non_author_thumbs_down.append(login.lower())

        for comment in thread.comments:
            if comment.id == root_comment.id:
                continue
            if is_csr_metadata_comment(comment.body):
                continue
            reply_text = _strip_blockquote_lines(comment.body)
            if not reply_text:
                continue
            comment_login = comment.author_login.strip()
            if comment_login:
                replies_by_login.setdefault(comment_login.lower(), []).append(reply_text)
            if _is_author(comment.author_login, pr_author_login):
                author_replies.append(reply_text)

    if severity == "P0":
        # Non-author explicit dismissal takes precedence over an earlier author dispute.
        if non_author_cmds:
            finding.status = "dismissed"
            finding.dismissal_reason = non_author_cmds[-1].reason
            return
        for login_key in non_author_thumbs_down:
            for reply_text in reversed(replies_by_login.get(login_key, [])):
                if not _is_non_rejection_reply(reply_text):
                    finding.status = "dismissed"
                    finding.dismissal_reason = reply_text
                    return

        if is_addressed:
            return
        if author_cmds:
            finding.status = "author_disputed_p0"
            finding.dismissal_reason = author_cmds[-1].reason
            return
        author_dispute_replies = [
            reply_text for reply_text in author_replies if not _is_non_rejection_reply(reply_text)
        ]
        if author_dispute_replies:
            finding.status = "author_disputed_p0"
            finding.dismissal_reason = author_dispute_replies[-1]
            return
        if author_thumbs_down:
            finding.status = "author_disputed_p0"
            finding.dismissal_reason = "author reacted -1"
            return
        return

    if severity == "P1":
        if commands:
            finding.status = "dismissed"
            finding.dismissal_reason = commands[-1].reason
            return
        if is_addressed:
            return
        for login_key in thumbs_down_logins:
            for reply_text in reversed(replies_by_login.get(login_key, [])):
                if not _is_non_rejection_reply(reply_text):
                    finding.status = "dismissed"
                    finding.dismissal_reason = reply_text
                    return
        return

    # P2 (and any lower/advisory severity)
    if commands:
        finding.status = "dismissed"
        finding.dismissal_reason = commands[-1].reason
        return
    if is_addressed:
        return
    if any_thumbs_down:
        finding.status = "dismissed"
        finding.dismissal_reason = f"thumbs_down by {any_thumbs_down[-1]}"
        return
    if thread is not None and thread.is_resolved:
        finding.status = "dismissed"
        finding.dismissal_reason = "thread resolved"


def sync_review_state(
    pr_info: PRInfo,
    pr_comments: list[PRComment],
    threads: list[ReviewThread],
) -> ReviewState:
    """Reconstruct review convergence state and apply tiered online dismissals."""
    best_state: dict[str, Any] | None = None
    best_state_ts = ""
    summary_comment_id: str | None = None
    outside_diff_comment_id: str | None = None
    best_outside_ts = ""

    round_history_ts: dict[str, tuple[str, str]] = {}

    for comment in pr_comments:
        state_tag = parse_state_tag(comment.body)
        if state_tag is not None:
            cand_round = state_tag["round"]
            cand_ts = comment.created_at.strip()
            for h_round, h_commit in (state_tag.get("history") or {}).items():
                h_key = str(h_round)
                prev_h = round_history_ts.get(h_key)
                if prev_h is None or _should_replace_comment(cand_ts, prev_h[0]):
                    round_history_ts[h_key] = (cand_ts, str(h_commit))
            r_key = str(cand_round)
            prev_r = round_history_ts.get(r_key)
            if prev_r is None or _should_replace_comment(cand_ts, prev_r[0]):
                round_history_ts[r_key] = (cand_ts, str(state_tag["commit"]))
            if (
                best_state is None
                or cand_round > best_state["round"]
                or (
                    cand_round == best_state["round"]
                    and _should_replace_comment(cand_ts, best_state_ts)
                )
            ):
                best_state = state_tag
                best_state_ts = cand_ts
                summary_comment_id = comment.id

        if has_outside_diff_tag(comment.body):
            cand_ts = comment.created_at.strip()
            if outside_diff_comment_id is None or _should_replace_comment(
                cand_ts, best_outside_ts
            ):
                outside_diff_comment_id = comment.id
                best_outside_ts = cand_ts

    round_num = best_state["round"] if best_state is not None else 0
    last_reviewed_commit = best_state["commit"] if best_state is not None else None
    open_ids_from_state: set[str] | None = (
        set(best_state["open_ids"]) if best_state is not None else None
    )
    dismissed_ids_from_state: set[str] | None = (
        set(best_state["dismissed_ids"])
        if best_state is not None and "dismissed_ids" in best_state
        else None
    )
    addressed_ids_from_state: set[str] | None = (
        set(best_state["addressed_ids"])
        if best_state is not None and "addressed_ids" in best_state
        else None
    )
    round_history = {
        k: round_history_ts[k][1] for k in sorted(round_history_ts, key=int)
    }

    records_by_id: dict[str, _FindingRecord] = {}
    summary_finding_ids: set[str] = set()
    container_rel_ts: dict[str, str] = {}

    def _register_tag(
        tag: dict[str, Any],
        comment: PRComment,
        *,
        thread: ReviewThread | None,
        single_tag_in_comment: bool,
        from_summary: bool = False,
        is_container: bool = False,
    ) -> None:
        finding_id = tag["id"]
        related_locations = parse_related_locations_payload(tag.get("related_locations"))
        if finding_id in records_by_id:
            if is_container:
                cand_ts = comment.created_at.strip()
                prev_ts = container_rel_ts.get(finding_id)
                if prev_ts is None or _should_replace_comment(cand_ts, prev_ts):
                    existing_finding = records_by_id[finding_id].finding
                    if related_locations:
                        existing_finding.related_locations = merge_related_locations(existing_finding.related_locations, related_locations)
                    tag_sev = str(tag.get("severity") or "").strip().upper()
                    if tag_sev in _VALID_SEVERITIES and severity_rank(tag_sev) < severity_rank(existing_finding.severity):
                        existing_finding.severity = tag_sev
                    container_rel_ts[finding_id] = cand_ts
            return
        if is_container:
            container_rel_ts[finding_id] = comment.created_at.strip()
        if from_summary and tag["scope"].strip().lower() == "in_diff":
            summary_finding_ids.add(finding_id)
        if open_ids_from_state is None or finding_id in open_ids_from_state:
            status = "open"
        elif dismissed_ids_from_state is not None and finding_id in dismissed_ids_from_state:
            status = "dismissed"
        elif addressed_ids_from_state is not None and finding_id in addressed_ids_from_state:
            status = "addressed"
        else:
            status = "addressed"
        if thread is not None:
            file_path = thread.path or str(tag.get("file") or "")
            if thread.start_line is not None or thread.line is not None:
                start_line = thread.start_line if thread.start_line is not None else (thread.line or 0)
                end_line = thread.line if thread.line is not None else start_line
            else:
                start_line, end_line = int(tag.get("start_line") or 0), int(tag.get("end_line") or tag.get("start_line") or 0)
        else:
            file_path = str(tag.get("file") or "")
            start_line = int(tag.get("start_line") or 0)
            end_line = int(tag.get("end_line") or start_line)
        fallback_title = f"{tag['category']} ({finding_id})"
        tag_title = str(tag.get("title") or "").strip()
        title = tag_title or (_extract_title_from_body(comment.body, fallback_title) if single_tag_in_comment else fallback_title)
        raw_fix_code = tag.get("suggested_fix_code")
        comment_url = (comment.url.strip() or None) if (thread is not None and comment.url) else None
        records_by_id[finding_id] = _FindingRecord(
            finding=TrackedFinding(
                id=finding_id, fp=tag["fp"], file=file_path, start_line=start_line, end_line=end_line,
                severity=tag["severity"] if tag.get("severity") in _VALID_SEVERITIES else "P2",
                category=tag["category"], title=title, claim=str(tag.get("claim") or ""),
                diff_scope="outside_diff" if tag.get("scope") == "outside_diff" else "in_diff",
                status=status, round_introduced=tag["round"], suggested_fix=str(tag.get("suggested_fix") or ""),
                suggested_fix_code=raw_fix_code if isinstance(raw_fix_code, str) else None,
                comment_url=comment_url, related_locations=related_locations,
            ),
            thread=thread, root_comment=comment,
        )

    # Scan inline review threads first so thread metadata takes precedence over folded summaries.
    for thread in threads:
        for comment in thread.comments:
            tags = parse_finding_tags(comment.body)
            single = len(tags) == 1
            for tag in tags:
                _register_tag(tag, comment, thread=thread, single_tag_in_comment=single)

    for comment in pr_comments:
        tags = parse_finding_tags(comment.body)
        has_state = parse_state_tag(comment.body) is not None
        is_container = has_state or has_outside_diff_tag(comment.body)
        single = len(tags) == 1 and not is_container
        for tag in tags:
            _register_tag(
                tag, comment, thread=None, single_tag_in_comment=single,
                from_summary=has_state, is_container=is_container,
            )

    # Harvest explicit `dismiss <ID>: <reason>` commands from non-metadata comments.
    commands_by_id: dict[str, list[_DismissCommand]] = {}

    def _collect_commands(comment: PRComment) -> None:
        if is_csr_metadata_comment(comment.body):
            return
        for fid, reason in parse_dismiss_commands(comment.body):
            commands_by_id.setdefault(fid, []).append(
                _DismissCommand(
                    actor_login=comment.author_login,
                    reason=reason,
                    is_author=_is_author(comment.author_login, pr_info.author_login),
                    is_verified_non_author=_is_verified_non_author(
                        comment.author_login, pr_info.author_login
                    ),
                )
            )

    for comment in pr_comments:
        _collect_commands(comment)
    for thread in threads:
        for comment in thread.comments:
            _collect_commands(comment)

    for finding_id, record in records_by_id.items():
        _apply_dismissal_rules(
            record,
            commands_by_id.get(finding_id, []),
            pr_info.author_login,
        )

    ordered_findings = [
        records_by_id[fid].finding
        for fid in sorted(records_by_id, key=_finding_sort_key)
    ]
    return ReviewState(
        round=round_num,
        last_reviewed_commit=last_reviewed_commit,
        summary_comment_id=summary_comment_id,
        outside_diff_comment_id=outside_diff_comment_id,
        findings=ordered_findings,
        round_history=round_history,
        summary_finding_ids=sorted(summary_finding_ids, key=_finding_sort_key),
    )


def dedup_pass1_findings(findings: list[Pass1Finding]) -> list[Pass1Finding]:
    """Merge Pass 1 findings sharing file, category, and start line within 5 lines."""
    indexed = list(enumerate(findings))
    indexed.sort(
        key=lambda item: (
            severity_rank(item[1].severity),
            norm_dedup_file(item[1].file),
            norm_dedup_category(item[1].category),
            item[1].start_line,
            item[1].end_line,
            item[1].temp_id,
            item[0],
        )
    )

    kept: list[tuple[int, Pass1Finding]] = []
    for orig_idx, candidate in indexed:
        cand_file = norm_dedup_file(candidate.file)
        cand_cat = norm_dedup_category(candidate.category)
        merged_idx: int | None = None
        for pos, (_, existing) in enumerate(kept):
            if (
                norm_dedup_file(existing.file) == cand_file
                and norm_dedup_category(existing.category) == cand_cat
                and abs(candidate.start_line - existing.start_line) <= 5
            ):
                merged_idx = pos
                break

        if merged_idx is None:
            kept.append((orig_idx, replace(candidate, evidence_symbols=list(candidate.evidence_symbols))))
            continue

        keep_orig_idx, winner = kept[merged_idx]
        merged_symbols = list(winner.evidence_symbols)
        for sym in candidate.evidence_symbols:
            if sym not in merged_symbols:
                merged_symbols.append(sym)
        fix_code = winner.suggested_fix_code or candidate.suggested_fix_code
        kept[merged_idx] = (
            keep_orig_idx,
            replace(winner, evidence_symbols=merged_symbols, suggested_fix_code=fix_code),
        )

    kept.sort(key=lambda item: item[0])
    return [item[1] for item in kept]


def _append_rationale(existing: str, note: str) -> str:
    base = existing.strip()
    return f"{base} {note}".strip() if base else note


def _highest_finding_number(findings: list[TrackedFinding]) -> int:
    highest = 0
    for finding in findings:
        match = _FINDING_ID_NUM_RE.match(finding.id.strip())
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def apply_pass2_verdicts(
    pass1_findings: list[Pass1Finding],
    verdicts: list[Pass2Verdict],
    prior_updates: dict[str, str],
    prior_state: ReviewState,
    incremental: bool,
    *,
    strictness: int = 2,
    cluster_aliases: dict[str, str] | None = None,
) -> tuple[list[TrackedFinding], list[Pass2Verdict]]:
    """Apply Pass 2 filter-only verdicts and prior-finding status updates."""
    if isinstance(strictness, bool) or not isinstance(strictness, int) or strictness not in (1, 2, 3):
        raise ValueError(f"Expected strictness to be 1, 2, or 3, got {strictness!r}")
    updated_findings: list[TrackedFinding] = [replace(f, related_locations=list(f.related_locations)) for f in prior_state.findings]
    prior_by_id = {f.id: f for f in updated_findings}

    for fid, raw_status in prior_updates.items():
        existing = prior_by_id.get(fid)
        if existing is None or existing.status not in OPEN_STATUSES:
            continue
        norm_status = raw_status.strip().lower()
        if norm_status == "addressed":
            existing.status = "addressed"
        elif norm_status == "still_open" and existing.status != "author_disputed_p0":
            existing.status = "still_open"

    existing_open_by_fp = {f.fp: f for f in updated_findings if f.status in OPEN_STATUSES}
    existing_dismissed_by_fp = {f.fp: f for f in updated_findings if f.status == "dismissed"}
    existing_dismissed_fps = set(existing_dismissed_by_fp)
    existing_open_by_temp_id: dict[str, TrackedFinding] = {}
    existing_dismissed_by_temp_id: dict[str, TrackedFinding] = {}
    suppressed_temp_ids: dict[str, str] = {}

    pass1_by_id = {f.temp_id: f for f in pass1_findings}
    explicit_verdict_ids = {v.temp_id for v in verdicts}
    effective_verdicts = expand_clustered_verdicts(pass1_findings, verdicts, cluster_aliases, incremental=incremental)
    auto_expanded_alias_ids = {v.temp_id for v in effective_verdicts if v.temp_id not in explicit_verdict_ids}
    next_id_num = _highest_finding_number(updated_findings)
    new_round = prior_state.round + 1

    validated_verdicts: list[Pass2Verdict] = []
    candidate_confirmed: list[tuple[int, Pass2Verdict, Pass1Finding]] = []
    for orig_idx, verdict in enumerate(effective_verdicts):
        out_v = replace(
            verdict,
            verdict=verdict.verdict.strip().upper(),
            severity=verdict.severity.strip().upper(),
            reason_code=verdict.reason_code.strip().lower() if verdict.reason_code else None,
        )
        validated_verdicts.append(out_v)

        # Strict filter-only guard: Pass 2 may never introduce findings absent from Pass 1.
        if out_v.temp_id not in pass1_by_id:
            out_v.verdict = "REJECTED"
            out_v.reason_code = "invented_by_pass2"
            out_v.finding_id = None
            out_v.rationale = _append_rationale(
                out_v.rationale, "[filter-only guard] temp_id absent from Pass 1 findings."
            )
            continue

        p1 = pass1_by_id[out_v.temp_id]
        p1_sev = p1.severity.strip().upper()
        if out_v.severity not in _VALID_SEVERITIES:
            out_v.severity = p1_sev if p1_sev in _VALID_SEVERITIES else "P2"

        # P0 never-suppress guard: learned noise rules or implausible-edge-case filters may never drop a P0 finding.
        if (
            out_v.verdict == "REJECTED"
            and out_v.reason_code in ("noise_suppressed", "implausible_edge_case")
            and (p1_sev == "P0" or out_v.severity == "P0")
        ):
            reason_label = out_v.reason_code
            out_v.verdict = "CONFIRMED"
            out_v.severity = "P0"
            out_v.reason_code = None
            out_v.rationale = _append_rationale(
                out_v.rationale, f"[P0 guard] {reason_label} overridden; P0 findings cannot be suppressed."
            )

        # Incremental lock guard: verified P0 findings and incremental-diff-triggered P1 contract breaks pass through.
        if incremental and out_v.verdict == "REJECTED" and out_v.reason_code == "out_of_incremental_scope":
            if out_v.severity == "P0":
                out_v.verdict = "CONFIRMED"
                out_v.reason_code = None
                out_v.rationale = _append_rationale(
                    out_v.rationale, "[P0 guard] out_of_incremental_scope overridden for verified P0 finding."
                )
            elif is_incremental_contract_break_p1(p1, out_v):
                out_v.verdict = "CONFIRMED"
                out_v.reason_code = None
                out_v.rationale = _append_rationale(
                    out_v.rationale,
                    "[incremental contract-break guard] P1 outside_diff directly broken by incremental diff allowed.",
                )

        if out_v.verdict != "CONFIRMED":
            continue

        # Critical-only strictness (level 3) suppresses P2 findings deterministically.
        if strictness >= 3 and out_v.severity == "P2":
            out_v.verdict, out_v.reason_code, out_v.finding_id = "REJECTED", "below_strictness_threshold", None
            suppressed_temp_ids[out_v.temp_id] = "below_strictness_threshold"
            out_v.rationale = _append_rationale(
                out_v.rationale, "[strictness=3] P2 finding suppressed under critical-only strictness."
            )
            continue

        fp = effective_candidate_fp(p1, out_v)
        out_v.fp = fp

        if fp in existing_dismissed_by_fp:
            out_v.verdict, out_v.reason_code, out_v.finding_id = "REJECTED", "already_dismissed", None
            existing_dismissed_by_temp_id[out_v.temp_id] = existing_dismissed_by_fp[fp]
            suppressed_temp_ids[out_v.temp_id] = "already_dismissed"
            continue

        if fp in existing_open_by_fp:
            out_v.verdict = "REJECTED"
            out_v.reason_code = "duplicate"
            out_v.finding_id = None
            existing_open_by_temp_id[out_v.temp_id] = existing_open_by_fp[fp]
            continue

        candidate_confirmed.append((orig_idx, out_v, p1))

    # Deduplicate newly confirmed findings AFTER Pass 2 validation so a confirmed
    # overlapping finding is never falsely rejected as invented_by_pass2.
    candidate_confirmed.sort(key=lambda item: (severity_rank(item[1].severity), item[1].temp_id, item[0]))
    kept_confirmed: list[tuple[int, Pass2Verdict, Pass1Finding]] = []
    kept_fps: dict[str, str] = {}
    dedup_redirect: dict[str, str] = {}
    for orig_idx, out_v, p1 in candidate_confirmed:
        cand_file = norm_dedup_file(p1.file)
        cand_cat = norm_dedup_category(p1.category)
        winner_temp_id: str | None = kept_fps.get(out_v.fp or "")
        if winner_temp_id is None:
            for _, kept_v, kept_p1 in kept_confirmed:
                if (
                    norm_dedup_file(kept_p1.file) == cand_file
                    and norm_dedup_category(kept_p1.category) == cand_cat
                    and abs(p1.start_line - kept_p1.start_line) <= 5
                ):
                    winner_temp_id = kept_v.temp_id
                    break
        if winner_temp_id is not None:
            out_v.verdict, out_v.reason_code, out_v.finding_id = "REJECTED", "duplicate", None
            out_v.merged_into = winner_temp_id
            dedup_redirect[out_v.temp_id] = winner_temp_id
            out_v.rationale = _append_rationale(
                out_v.rationale, f"[dedup] Overlapping confirmed finding; kept {winner_temp_id}."
            )
            continue
        kept_fps[out_v.fp or ""] = out_v.temp_id
        kept_confirmed.append((orig_idx, out_v, p1))

    kept_confirmed.sort(key=lambda item: item[0])
    confirmed_by_temp_id: dict[str, TrackedFinding] = {}
    for _, out_v, p1 in kept_confirmed:
        next_id_num += 1
        finding_id = f"F-{next_id_num:03d}"
        out_v.finding_id = finding_id

        tracked = TrackedFinding(
            id=finding_id, fp=out_v.fp or "", file=p1.file,
            start_line=p1.start_line, end_line=p1.end_line,
            severity=out_v.severity, category=p1.category, title=p1.title, claim=p1.claim,
            diff_scope=p1.diff_scope, status="open", round_introduced=new_round,
            suggested_fix=p1.suggested_fix, suggested_fix_code=p1.suggested_fix_code,
        )
        apply_suggested_fix_refinement(tracked, out_v)
        confirmed_by_temp_id[out_v.temp_id] = tracked
        updated_findings.append(tracked)

    collect_merged_related_locations(
        validated_verdicts, pass1_by_id, confirmed_by_temp_id, dedup_redirect,
        cluster_aliases=cluster_aliases, auto_expanded_alias_ids=auto_expanded_alias_ids,
        existing_open_by_temp_id=existing_open_by_temp_id,
        existing_open_by_fp=existing_open_by_fp, existing_dismissed_fps=existing_dismissed_fps,
        existing_dismissed_by_temp_id=existing_dismissed_by_temp_id,
        suppressed_temp_ids=suppressed_temp_ids, updated_findings=updated_findings,
        next_id_num=next_id_num, new_round=new_round, strictness=strictness,
    )
    return updated_findings, validated_verdicts
