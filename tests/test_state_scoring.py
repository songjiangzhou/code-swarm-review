"""Unit tests for fingerprints, online state sync, tiered dismissal, and scoring."""

from __future__ import annotations

import unittest

from core.config import AutoApproveConfig
from core.fingerprints import (
    compute_finding_fp,
    encode_finding_tag,
    encode_state_tag,
    has_outside_diff_tag,
    parse_dismiss_commands,
    parse_finding_tags,
    parse_state_tag,
)
from core.models import (
    PRComment,
    PRInfo,
    Pass1Finding,
    Pass2Verdict,
    Reaction,
    ReviewState,
    ReviewThread,
    SCMCapabilities,
    TrackedFinding,
)
from core.scoring import compute_score, evaluate_auto_approve
from core.state import apply_pass2_verdicts, dedup_pass1_findings, sync_review_state


def _make_pr(
    *,
    author_login: str = "alice",
    state: str = "OPEN",
    is_draft: bool = False,
    head_sha: str = "head111122223333",
) -> PRInfo:
    return PRInfo(
        id="42",
        number=42,
        title="Tighten auth middleware",
        body="Updates token refresh logic",
        url="https://example.com/org/repo/pull/42",
        state=state,
        is_draft=is_draft,
        author_login=author_login,
        base_branch="main",
        head_branch="feat/auth",
        base_sha="base000011112222",
        head_sha=head_sha,
    )


def _make_finding(
    finding_id: str = "F-001",
    *,
    fp: str = "deadbeef1234",
    file: str = "src/auth.py",
    start_line: int = 10,
    end_line: int = 15,
    severity: str = "P1",
    category: str = "correctness",
    title: str = "Null check missing",
    claim: str = "May dereference None when session is absent.",
    diff_scope: str = "in_diff",
    status: str = "open",
    round_introduced: int = 1,
) -> TrackedFinding:
    return TrackedFinding(
        id=finding_id,
        fp=fp,
        file=file,
        start_line=start_line,
        end_line=end_line,
        severity=severity,
        category=category,
        title=title,
        claim=claim,
        diff_scope=diff_scope,
        status=status,
        round_introduced=round_introduced,
    )


def _make_pass1(
    temp_id: str,
    *,
    slice_id: str = "slice-01",
    file: str = "src/auth.py",
    start_line: int = 10,
    end_line: int = 14,
    severity: str = "P1",
    category: str = "correctness",
    title: str = "Missing guard",
    claim: str = "Session may be None",
    diff_scope: str = "in_diff",
    evidence_symbols: list[str] | None = None,
    suggested_fix_code: str | None = None,
) -> Pass1Finding:
    return Pass1Finding(
        temp_id=temp_id,
        slice_id=slice_id,
        file=file,
        start_line=start_line,
        end_line=end_line,
        severity=severity,
        category=category,
        title=title,
        claim=claim,
        trigger_scenario="Unauthenticated call reaches handler.",
        evidence_symbols=evidence_symbols if evidence_symbols is not None else ["auth.verify"],
        suggested_fix="Add None check before reading attributes.",
        diff_scope=diff_scope,
        suggested_fix_code=suggested_fix_code,
    )


class TestFingerprints(unittest.TestCase):
    def test_fingerprint_state_and_dismiss_command_roundtrip(self) -> None:
        fp1 = compute_finding_fp("./src/auth.py", " Auth.Verify ", "Data_Loss", "Token Race Condition!")
        fp2 = compute_finding_fp("src/auth.py", "auth.verify", "data-loss", "token-race-condition")
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(fp1), 12)
        self.assertRegex(fp1, r"^[0-9a-f]{12}$")

        state_tag = encode_state_tag(2, "abc123def456", 4, ["F-002", "F-005"])
        self.assertEqual(
            state_tag,
            "<!-- csr:state version=1 round=2 commit=abc123def456 score=4/5 open=F-002,F-005 -->",
        )
        parsed_state = parse_state_tag(f"Summary header\n{state_tag}\n")
        self.assertEqual(
            parsed_state,
            {
                "version": 1,
                "round": 2,
                "commit": "abc123def456",
                "score": 4,
                "open_ids": ["F-002", "F-005"],
            },
        )

        # Empty open_ids roundtrip (both encoded open=none and legacy open=)
        empty_state_tag = encode_state_tag(3, "fff000", 5, [])
        self.assertEqual(parse_state_tag(empty_state_tag)["open_ids"], [])
        legacy_empty = "<!-- csr:state version=1 round=2 commit=bbb222 score=5/5 open= -->"
        parsed_legacy = parse_state_tag(legacy_empty)
        self.assertEqual(parsed_legacy["score"], 5)
        self.assertEqual(parsed_legacy["open_ids"], [])

        # Finding tag roundtrip
        ftag = encode_finding_tag("F-002", fp1, "P1", "concurrency", "in_diff", 1)
        self.assertEqual(
            ftag,
            f"<!-- csr:finding version=1 id=F-002 fp={fp1} severity=P1 category=concurrency scope=in_diff round=1 -->",
        )
        parsed_findings = parse_finding_tags(f"Inline note\n{ftag}")
        self.assertEqual(
            parsed_findings,
            [
                {
                    "version": 1,
                    "id": "F-002",
                    "fp": fp1,
                    "severity": "P1",
                    "category": "concurrency",
                    "scope": "in_diff",
                    "round": 1,
                }
            ],
        )

        # Outside-diff marker helper
        self.assertTrue(has_outside_diff_tag("Header\n<!-- csr:outside-diff version=1 -->"))
        self.assertFalse(has_outside_diff_tag("Plain comment"))

        # Dismiss command parser (case-insensitive on dismiss and ID)
        body = (
            "Looks intentional to me.\n"
            "dismiss F-003: handled by API gateway\n"
            "DISMISS f-010: covered by upstream validator  \n"
            "dismiss F-011:   \n"
            "Note: dismiss <ID>: <reason>\n"
        )
        self.assertEqual(
            parse_dismiss_commands(body),
            [
                ("F-003", "handled by API gateway"),
                ("F-010", "covered by upstream validator"),
            ],
        )

    def test_finding_tag_file_and_lines_roundtrip_with_special_chars(self) -> None:
        raw_path = r".\src\my module\check #1?a-->b café.py"
        tag = encode_finding_tag(
            "F-007",
            "deadbeef0007",
            "P1",
            "logic",
            "outside_diff",
            2,
            commit="sha222",
            file_path=raw_path,
            start_line=12,
            end_line=18,
        )
        self.assertNotIn("-->", tag[4:-3])
        parsed = parse_finding_tags(tag)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["file"], "src/my module/check #1?a-->b café.py")
        self.assertEqual(parsed[0]["start_line"], 12)
        self.assertEqual(parsed[0]["end_line"], 18)

        # Single-line normalization and omission when lines are 0
        single_tag = encode_finding_tag(
            "F-008",
            "deadbeef0008",
            "P2",
            "style",
            "in_diff",
            1,
            file_path="src/a.py",
            start_line=5,
            end_line=0,
        )
        single_parsed = parse_finding_tags(single_tag)[0]
        self.assertEqual(single_parsed["start_line"], 5)
        self.assertEqual(single_parsed["end_line"], 5)

        zero_tag = encode_finding_tag(
            "F-009",
            "deadbeef0009",
            "P2",
            "style",
            "in_diff",
            1,
            file_path="src/a.py",
            start_line=0,
            end_line=0,
        )
        self.assertNotIn("lines=", zero_tag)
        zero_parsed = parse_finding_tags(zero_tag)[0]
        self.assertEqual(zero_parsed.get("start_line", 0), 0)
        self.assertEqual(zero_parsed.get("end_line", 0), 0)

        # sync_review_state restores file/lines when thread is None
        pr = _make_pr()
        state = sync_review_state(
            pr,
            [
                PRComment(id="sum", author_login="bot", body=encode_state_tag(2, "sha222", 3, ["F-007"])),
                PRComment(id="out", author_login="bot", body=tag),
            ],
            [],
        )
        self.assertEqual(len(state.findings), 1)
        self.assertEqual(state.findings[0].file, "src/my module/check #1?a-->b café.py")
        self.assertEqual(state.findings[0].start_line, 12)
        self.assertEqual(state.findings[0].end_line, 18)


class TestStateSyncAndTieredDismissal(unittest.TestCase):
    def test_p2_author_dismiss_clears_to_5_of_5(self) -> None:
        pr = _make_pr(author_login="alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=f"Summary\n{encode_state_tag(1, 'sha1', 4, ['F-001', 'F-002'])}",
            created_at="2026-12-24T01:00:00Z",
        )
        # F-001: dismissed by author -1 reaction only
        t1 = ReviewThread(
            id="t-1",
            path="src/a.py",
            line=10,
            is_resolved=False,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=f"N+1 query\n{encode_finding_tag('F-001', 'fp0000000001', 'P2', 'perf', 'in_diff', 1)}",
                    reactions=[Reaction(content="-1", user_login="alice")],
                )
            ],
        )
        # F-002: dismissed by silent thread resolution on P2
        t2 = ReviewThread(
            id="t-2",
            path="src/b.py",
            line=20,
            is_resolved=True,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=f"Leak risk\n{encode_finding_tag('F-002', 'fp0000000002', 'P2', 'resource', 'in_diff', 1)}",
                )
            ],
        )
        state = sync_review_state(pr, [state_comment], [t1, t2])
        self.assertEqual(state.round, 1)
        self.assertEqual(state.last_reviewed_commit, "sha1")
        self.assertEqual(state.summary_comment_id, "c-summary")
        self.assertIsNone(state.outside_diff_comment_id)
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertEqual(by_id["F-002"].status, "dismissed")

        score = compute_score(state.findings)
        self.assertEqual(score.score, 5)
        self.assertTrue(score.merge_allowed)

    def test_silent_resolve_does_not_dismiss_p1(self) -> None:
        pr = _make_pr(author_login="alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 3, ["F-001", "F-002"]),
        )
        # Silent resolve with no reply
        t1 = ReviewThread(
            id="t-1",
            path="src/auth.py",
            line=42,
            is_resolved=True,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=f"Bug\n{encode_finding_tag('F-001', 'fp0000000001', 'P1', 'logic', 'in_diff', 1)}",
                )
            ],
        )
        # -1 reaction alone with no reply also must not dismiss P1
        t2 = ReviewThread(
            id="t-2",
            path="src/auth.py",
            line=50,
            is_resolved=False,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=f"Bug 2\n{encode_finding_tag('F-002', 'fp0000000002', 'P1', 'logic', 'in_diff', 1)}",
                    reactions=[Reaction(content="-1", user_login="alice")],
                )
            ],
        )
        state = sync_review_state(pr, [state_comment], [t1, t2])
        by_id = {f.id: f for f in state.findings}
        self.assertIn(by_id["F-001"].status, {"open", "still_open"})
        self.assertIn(by_id["F-002"].status, {"open", "still_open"})
        self.assertEqual(compute_score(state.findings).score, 3)

    def test_p1_with_explicit_rationale_reply_dismisses(self) -> None:
        pr = _make_pr(author_login="alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 3, ["F-001", "F-002"]),
        )
        outside_comment = PRComment(
            id="c-outside",
            author_login="csr-bot",
            body=(
                "Outside diff\n<!-- csr:outside-diff version=1 -->\n"
                f"Caller issue\n{encode_finding_tag('F-002', 'fp0000000002', 'P1', 'contract', 'outside_diff', 1)}\n"
                "Hint: reply `dismiss <ID>: <reason>`"
            ),
        )
        dismiss_cmd = PRComment(
            id="c-reply",
            author_login="alice",
            body="dismiss F-002: caller only runs behind schema validator",
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/auth.py",
            line=42,
            is_resolved=True,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=f"Bug\n{encode_finding_tag('F-001', 'fp0000000001', 'P1', 'logic', 'in_diff', 1)}",
                    reactions=[Reaction(content="-1", user_login="alice")],
                ),
                PRComment(
                    id="tc-1r",
                    author_login="alice",
                    body="Intentional fallback for legacy clients; tracked in OPS-91.",
                ),
            ],
        )
        state = sync_review_state(pr, [state_comment, outside_comment, dismiss_cmd], [t1])
        self.assertEqual(state.outside_diff_comment_id, "c-outside")
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertIn("legacy clients", by_id["F-001"].dismissal_reason or "")
        self.assertEqual(by_id["F-002"].status, "dismissed")
        self.assertEqual(
            by_id["F-002"].dismissal_reason,
            "caller only runs behind schema validator",
        )
        self.assertEqual(compute_score(state.findings).score, 5)

    def test_author_cannot_self_dismiss_p0_for_auto_approve(self) -> None:
        pr = _make_pr(author_login="Alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 2, ["F-001"]),
        )
        dismiss_cmd = PRComment(
            id="c-author-dismiss",
            author_login="alice",  # case-insensitive match to PR author "Alice"
            body="dismiss F-001: ship it anyway",
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/db.py",
            line=15,
            is_resolved=True,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=f"Crash on empty row\n{encode_finding_tag('F-001', 'fp0000000001', 'P0', 'crash', 'in_diff', 1)}",
                    reactions=[Reaction(content="-1", user_login="ALICE")],
                ),
                PRComment(
                    id="tc-1r",
                    author_login="alice",
                    body="Should not happen in prod",
                ),
            ],
        )
        state = sync_review_state(pr, [state_comment, dismiss_cmd], [t1])
        self.assertEqual(len(state.findings), 1)
        self.assertEqual(state.findings[0].status, "author_disputed_p0")

        score = compute_score(state.findings)
        self.assertEqual(score.score, 2)
        self.assertFalse(score.merge_allowed)

        # Even if caller passes a synthetic score=5, author_disputed_p0 withholds auto_approve
        fake_5 = compute_score([])
        decision = evaluate_auto_approve(
            fake_5,
            pr,
            pr.head_sha,
            ["src/db.py"],
            "LOW",
            AutoApproveConfig(),
            SCMCapabilities(),
            state.findings,
        )
        self.assertFalse(decision.should_approve)
        self.assertTrue(any("disputed" in r.lower() for r in decision.reasons))

    def test_non_author_reviewer_can_dismiss_p0(self) -> None:
        pr = _make_pr(author_login="alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 2, ["F-001", "F-002", "F-003", "F-004"]),
        )
        reviewer_cmd = PRComment(
            id="c-rev",
            author_login="bob",
            body="dismiss F-001: verified protected by WAF rule #18",
        )
        # F-001: non-author dismiss command (even after author disputed)
        t1 = ReviewThread(
            id="t-1",
            path="src/auth.py",
            line=10,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-001", "fp1", "P0", "security", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="alice")],
                )
            ],
        )
        # F-002: non-author -1 + reply
        t2 = ReviewThread(
            id="t-2",
            path="src/auth.py",
            line=20,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp2", "P0", "crash", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="carol")],
                ),
                PRComment(
                    id="tc-2r",
                    author_login="carol",
                    body="Guard already exists in caller middleware.",
                ),
            ],
        )
        # F-003: non-author -1 WITHOUT reply -> stays open
        t3 = ReviewThread(
            id="t-3",
            path="src/auth.py",
            line=30,
            is_resolved=True,
            comments=[
                PRComment(
                    id="tc-3",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-003", "fp3", "P0", "crash", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="bob")],
                )
            ],
        )
        # F-004: empty/unattributed login cannot dismiss P0
        anon_cmd = PRComment(
            id="c-anon",
            author_login="",
            body="dismiss F-004: anonymous override",
        )
        t4 = ReviewThread(
            id="t-4",
            path="src/auth.py",
            line=40,
            comments=[
                PRComment(
                    id="tc-4",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-004", "fp4", "P0", "crash", "in_diff", 1),
                )
            ],
        )
        state = sync_review_state(
            pr, [state_comment, reviewer_cmd, anon_cmd], [t1, t2, t3, t4]
        )
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertEqual(by_id["F-002"].status, "dismissed")
        self.assertEqual(by_id["F-003"].status, "open")
        self.assertEqual(by_id["F-004"].status, "open")

    def test_state_sync_respects_open_ids_from_latest_round(self) -> None:
        pr = _make_pr(author_login="alice")
        old_summary = PRComment(
            id="c-1",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 3, ["F-001", "F-002"]),
            created_at="2026-12-24T01:00:00Z",
        )
        new_summary = PRComment(
            id="c-2",
            author_login="csr-bot",
            body=encode_state_tag(2, "sha2", 4, ["F-002"]),
            created_at="2026-12-24T02:00:00Z",
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/a.py",
            line=10,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-001", "fp1", "P1", "logic", "in_diff", 1),
                )
            ],
        )
        t2 = ReviewThread(
            id="t-2",
            path="src/b.py",
            line=20,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp2", "P2", "perf", "in_diff", 1),
                )
            ],
        )
        state = sync_review_state(pr, [new_summary, old_summary], [t1, t2])
        self.assertEqual(state.round, 2)
        self.assertEqual(state.last_reviewed_commit, "sha2")
        self.assertEqual(state.summary_comment_id, "c-2")
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "addressed")
        self.assertEqual(by_id["F-002"].status, "open")

    def test_empty_pr_author_login_cannot_dismiss_p0(self) -> None:
        pr = _make_pr(author_login="")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 2, ["F-001", "F-002"]),
        )
        dismiss_cmd = PRComment(
            id="c-dismiss",
            author_login="alice",
            body="dismiss F-001: self override attempt",
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/auth.py",
            line=10,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-001", "fp1", "P0", "security", "in_diff", 1),
                )
            ],
        )
        t2 = ReviewThread(
            id="t-2",
            path="src/auth.py",
            line=20,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp2", "P0", "crash", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="bob")],
                ),
                PRComment(
                    id="tc-2r",
                    author_login="bob",
                    body="Safe upstream.",
                ),
            ],
        )
        state = sync_review_state(pr, [state_comment, dismiss_cmd], [t1, t2])
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "open")
        self.assertEqual(by_id["F-002"].status, "open")

    def test_round3_resync_preserves_dismissed_and_blocks_reopen(self) -> None:
        pr = _make_pr(author_login="alice")
        r2_summary = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(2, "sha2", 5, []),
            created_at="2026-12-24T02:00:00Z",
        )
        p1_dismiss_cmd = PRComment(
            id="c-dismiss-p1",
            author_login="alice",
            body="dismiss F-001: handled by API gateway",
        )
        p0_reviewer_dismiss = PRComment(
            id="c-dismiss-p0",
            author_login="bob",
            body="dismiss F-003: mitigated at ingress",
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/api.py",
            line=15,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-001", "fp_r1_dismissed", "P1", "logic", "in_diff", 1),
                )
            ],
        )
        # Addressed P0 with a historical author reply must stay "addressed", never "author_disputed_p0".
        t2 = ReviewThread(
            id="t-2",
            path="src/db.py",
            line=30,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp_r1_p0_addressed", "P0", "crash", "in_diff", 1),
                ),
                PRComment(
                    id="tc-2r",
                    author_login="alice",
                    body="Let me double check this path.",
                ),
            ],
        )
        t3 = ReviewThread(
            id="t-3",
            path="src/edge.py",
            line=45,
            comments=[
                PRComment(
                    id="tc-3",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-003", "fp_r1_p0_dismissed", "P0", "security", "in_diff", 1),
                )
            ],
        )
        state = sync_review_state(
            pr, [r2_summary, p1_dismiss_cmd, p0_reviewer_dismiss], [t1, t2, t3]
        )
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertEqual(by_id["F-001"].dismissal_reason, "handled by API gateway")
        self.assertEqual(by_id["F-002"].status, "addressed")
        self.assertEqual(by_id["F-003"].status, "dismissed")
        self.assertEqual(by_id["F-003"].dismissal_reason, "mitigated at ingress")
        self.assertEqual(compute_score(state.findings).score, 5)

        # Round 3 --full re-discovers F-001 -> must be rejected as already_dismissed.
        p1_repeat = _make_pass1("S01-01", severity="P1", category="logic", title="Repeated finding")
        verdict_repeat = Pass2Verdict(
            temp_id="S01-01",
            verdict="CONFIRMED",
            severity="P1",
            fp="fp_r1_dismissed",
        )
        updated, validated = apply_pass2_verdicts(
            [p1_repeat], [verdict_repeat], prior_updates={}, prior_state=state, incremental=False
        )
        self.assertEqual(validated[0].verdict, "REJECTED")
        self.assertEqual(validated[0].reason_code, "already_dismissed")
        self.assertEqual(len(updated), 3)
        self.assertEqual(compute_score(updated).score, 5)

    def test_p1_fix_claim_reply_stays_open_and_respects_pass2_still_open(self) -> None:
        pr = _make_pr(author_login="alice")
        state_comment = PRComment(
            id="c-summary",
            author_login="csr-bot",
            body=encode_state_tag(1, "sha1", 3, ["F-001", "F-002", "F-003", "F-004", "F-005"]),
        )
        t1 = ReviewThread(
            id="t-1",
            path="src/auth.py",
            line=10,
            is_resolved=False,
            comments=[
                PRComment(
                    id="tc-1",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-001", "fp1", "P1", "logic", "in_diff", 1),
                ),
                PRComment(id="tc-1r", author_login="alice", body="Fixed in deadbeef"),
            ],
        )
        t2 = ReviewThread(
            id="t-2",
            path="src/auth.py",
            line=20,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp2", "P1", "logic", "in_diff", 1),
                ),
                PRComment(id="tc-2r", author_login="alice", body="Will fix"),
            ],
        )
        t3 = ReviewThread(
            id="t-3",
            path="src/auth.py",
            line=30,
            comments=[
                PRComment(
                    id="tc-3",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-003", "fp3", "P1", "logic", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="alice")],
                ),
                PRComment(id="tc-3r", author_login="alice", body="Fixed in deadbeef"),
            ],
        )
        t4 = ReviewThread(
            id="t-4",
            path="src/auth.py",
            line=40,
            comments=[
                PRComment(
                    id="tc-4",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-004", "fp4", "P1", "logic", "in_diff", 1),
                    reactions=[Reaction(content="-1", user_login="alice")],
                ),
                PRComment(id="tc-4r", author_login="alice", body="Can you clarify?"),
            ],
        )
        t5 = ReviewThread(
            id="t-5",
            path="src/auth.py",
            line=50,
            is_resolved=False,
            comments=[
                PRComment(
                    id="tc-5",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-005", "fp5", "P2", "style", "in_diff", 1),
                ),
                PRComment(id="tc-5r", author_login="alice", body="Fixed in deadbeef"),
            ],
        )
        state = sync_review_state(pr, [state_comment], [t1, t2, t3, t4, t5])
        by_id = {f.id: f for f in state.findings}
        for fid in ("F-001", "F-002", "F-003", "F-004", "F-005"):
            self.assertEqual(by_id[fid].status, "open", fid)

        updated, _ = apply_pass2_verdicts(
            [],
            [],
            prior_updates={
                "F-001": "still_open",
                "F-002": "addressed",
                "F-003": "addressed",
                "F-004": "addressed",
                "F-005": "addressed",
            },
            prior_state=state,
            incremental=True,
        )
        u_by_id = {f.id: f for f in updated}
        self.assertEqual(u_by_id["F-001"].status, "still_open")
        self.assertEqual(compute_score(updated).score, 3)

    def test_state_tag_persists_dismissed_addressed_and_history_on_round3(self) -> None:
        encoded = encode_state_tag(
            2,
            "sha2",
            5,
            [],
            dismissed_ids=["F-001"],
            addressed_ids=["F-002"],
            history={1: "sha1", 2: "sha2"},
        )
        parsed = parse_state_tag(encoded)
        self.assertEqual(
            parsed,
            {
                "version": 1,
                "round": 2,
                "commit": "sha2",
                "score": 5,
                "open_ids": [],
                "dismissed_ids": ["F-001"],
                "addressed_ids": ["F-002"],
                "history": {1: "sha1", 2: "sha2"},
            },
        )
        ftag = encode_finding_tag("F-001", "fp1", "P1", "logic", "in_diff", 1, commit="sha1")
        self.assertEqual(parse_finding_tags(ftag)[0]["commit"], "sha1")

        pr = _make_pr(author_login="alice")
        r2_summary = PRComment(
            id="c-sum",
            author_login="csr-bot",
            body=encoded,
            created_at="2026-12-24T02:00:00Z",
        )
        # No dismiss command comments remain visible; status must come from csr:state.
        t1 = ReviewThread(
            id="t-1",
            path="src/a.py",
            line=10,
            comments=[PRComment(id="tc-1", author_login="csr-bot", body=ftag)],
        )
        t2 = ReviewThread(
            id="t-2",
            path="src/b.py",
            line=20,
            comments=[
                PRComment(
                    id="tc-2",
                    author_login="csr-bot",
                    body=encode_finding_tag("F-002", "fp2", "P0", "crash", "in_diff", 1, commit="sha1"),
                ),
                PRComment(id="tc-2r", author_login="alice", body="Pushed a fix"),
            ],
        )
        state = sync_review_state(pr, [r2_summary], [t1, t2])
        self.assertEqual(state.round_history, {"1": "sha1", "2": "sha2"})
        by_id = {f.id: f for f in state.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertEqual(by_id["F-002"].status, "addressed")

        _, validated = apply_pass2_verdicts(
            [_make_pass1("S01-01", severity="P1", category="logic")],
            [Pass2Verdict(temp_id="S01-01", verdict="CONFIRMED", severity="P1", fp="fp1")],
            prior_updates={},
            prior_state=state,
            incremental=False,
        )
        self.assertEqual(validated[0].verdict, "REJECTED")
        self.assertEqual(validated[0].reason_code, "already_dismissed")


class TestDedupAndPass2(unittest.TestCase):
    def test_dedup_pass1_merges_within_5_lines_keeping_higher_severity(self) -> None:
        p2 = _make_pass1("S01-01", file="src/a.py", start_line=10, end_line=12, severity="P2", category="perf")
        p0 = _make_pass1(
            "S01-02",
            file="src/a.py",
            start_line=15,
            end_line=17,
            severity="P0",
            category="perf",
            suggested_fix_code="fix()",
        )
        far = _make_pass1("S01-03", file="src/a.py", start_line=21, end_line=23, severity="P1", category="perf")
        other_cat = _make_pass1("S01-04", file="src/a.py", start_line=10, end_line=12, severity="P1", category="logic")
        deduped = dedup_pass1_findings([p2, p0, far, other_cat])
        ids = {f.temp_id for f in deduped}
        self.assertEqual(ids, {"S01-02", "S01-03", "S01-04"})

        # Exact distance boundary: 5 merges, 6 stays separate
        b1 = _make_pass1("B1", file="src/b.py", start_line=10, end_line=10, severity="P2", category="perf")
        b2 = _make_pass1("B2", file="src/b.py", start_line=16, end_line=16, severity="P1", category="perf")
        self.assertEqual({f.temp_id for f in dedup_pass1_findings([b1, b2])}, {"B1", "B2"})

    def test_pass2_filter_only_rejects_invented_finding(self) -> None:
        prior = ReviewState(
            round=1,
            last_reviewed_commit="sha1",
            summary_comment_id="c-1",
            outside_diff_comment_id=None,
            findings=[
                _make_finding("F-001", fp="fp_open", status="open", severity="P1"),
                _make_finding("F-004", fp="fp_dismissed", status="dismissed", severity="P2"),
            ],
        )
        pass1 = [
            _make_pass1("S01-01", severity="P0", category="security", title="Auth bypass"),
            _make_pass1("S01-02", severity="P1", category="logic", title="Dup open"),
            _make_pass1("S01-03", severity="P2", category="style", title="Dup dismissed"),
            _make_pass1("S01-04", severity="P0", category="crash", title="Actually safe"),
            _make_pass1("S01-05", severity="P0", category="crash", title="Locked P0"),
        ]
        verdicts = [
            # Invented finding not in pass1
            Pass2Verdict(temp_id="INVENTED-99", verdict="CONFIRMED", severity="P1", rationale="new idea"),
            # Attempt to suppress verified P0 via noise_suppressed -> MUST be overridden to CONFIRMED
            Pass2Verdict(
                temp_id="S01-01",
                verdict="REJECTED",
                severity="P1",
                reason_code="noise_suppressed",
                rationale="noisy pattern",
            ),
            # Duplicate of prior open finding
            Pass2Verdict(temp_id="S01-02", verdict="CONFIRMED", severity="P1", fp="fp_open"),
            # Duplicate of prior dismissed finding
            Pass2Verdict(temp_id="S01-03", verdict="CONFIRMED", severity="P2", fp="fp_dismissed"),
            # Factual rejection of P0 IS allowed
            Pass2Verdict(
                temp_id="S01-04",
                verdict="REJECTED",
                severity="P0",
                reason_code="factually_incorrect",
                rationale="misread guard",
            ),
            # P0 cannot be blocked by out_of_incremental_scope
            Pass2Verdict(
                temp_id="S01-05",
                verdict="REJECTED",
                severity="P0",
                reason_code="out_of_incremental_scope",
                rationale="unchanged file",
            ),
        ]
        updated, validated = apply_pass2_verdicts(
            pass1, verdicts, prior_updates={"F-001": "still_open"}, prior_state=prior, incremental=True
        )
        v_by_temp = {v.temp_id: v for v in validated}
        self.assertEqual(v_by_temp["INVENTED-99"].verdict, "REJECTED")
        self.assertEqual(v_by_temp["INVENTED-99"].reason_code, "invented_by_pass2")

        self.assertEqual(v_by_temp["S01-01"].verdict, "CONFIRMED")
        self.assertEqual(v_by_temp["S01-01"].severity, "P0")
        self.assertIsNone(v_by_temp["S01-01"].reason_code)
        self.assertEqual(v_by_temp["S01-01"].finding_id, "F-005")

        self.assertEqual(v_by_temp["S01-02"].verdict, "REJECTED")
        self.assertEqual(v_by_temp["S01-02"].reason_code, "duplicate")

        self.assertEqual(v_by_temp["S01-03"].verdict, "REJECTED")
        self.assertEqual(v_by_temp["S01-03"].reason_code, "already_dismissed")

        self.assertEqual(v_by_temp["S01-04"].verdict, "REJECTED")
        self.assertEqual(v_by_temp["S01-04"].reason_code, "factually_incorrect")

        self.assertEqual(v_by_temp["S01-05"].verdict, "CONFIRMED")
        self.assertEqual(v_by_temp["S01-05"].finding_id, "F-006")

        f_by_id = {f.id: f for f in updated}
        self.assertEqual(f_by_id["F-001"].status, "still_open")
        self.assertEqual(f_by_id["F-004"].status, "dismissed")
        self.assertEqual(f_by_id["F-005"].status, "open")
        self.assertEqual(f_by_id["F-005"].round_introduced, 2)
        self.assertEqual(f_by_id["F-006"].status, "open")
        self.assertNotIn("INVENTED-99", {f.id for f in updated})

    def test_pass2_prior_updates_marks_addressed_and_preserves_disputed_p0(self) -> None:
        prior = ReviewState(
            round=1,
            last_reviewed_commit="sha1",
            summary_comment_id="c-1",
            outside_diff_comment_id=None,
            findings=[
                _make_finding("F-001", fp="fp1", severity="P1", status="open"),
                _make_finding("F-002", fp="fp2", severity="P0", status="author_disputed_p0"),
            ],
        )
        updated, _ = apply_pass2_verdicts(
            [], [], prior_updates={"F-001": "addressed", "F-002": "still_open"}, prior_state=prior, incremental=True
        )
        by_id = {f.id: f for f in updated}
        self.assertEqual(by_id["F-001"].status, "addressed")
        self.assertEqual(by_id["F-002"].status, "author_disputed_p0")

        updated_fixed, _ = apply_pass2_verdicts(
            [], [], prior_updates={"F-002": "addressed"}, prior_state=prior, incremental=True
        )
        by_id_fixed = {f.id: f for f in updated_fixed}
        self.assertEqual(by_id_fixed["F-002"].status, "addressed")

    def test_pass2_overlapping_confirmed_after_duplicate_rejection_and_dual_confirm(self) -> None:
        empty_prior = ReviewState(
            round=0,
            last_reviewed_commit=None,
            summary_comment_id=None,
            outside_diff_comment_id=None,
            findings=[],
        )
        # Case 1: S01-01 rejected as duplicate while overlapping S02-01 is confirmed (P1).
        p1_a = _make_pass1("S01-01", slice_id="slice-01", file="src/auth.py", start_line=10, end_line=12, severity="P1", category="logic", title="First duplicate")
        p1_b = _make_pass1("S02-01", slice_id="slice-02", file="src/auth.py", start_line=14, end_line=16, severity="P1", category="logic", title="Confirmed second")
        updated1, validated1 = apply_pass2_verdicts(
            [p1_a, p1_b],
            [
                Pass2Verdict(temp_id="S01-01", verdict="REJECTED", severity="P1", reason_code="duplicate", rationale="Same as S02-01"),
                Pass2Verdict(temp_id="S02-01", verdict="CONFIRMED", severity="P1", rationale="Real bug"),
            ],
            prior_updates={},
            prior_state=empty_prior,
            incremental=False,
        )
        v1_by_id = {v.temp_id: v for v in validated1}
        self.assertEqual(v1_by_id["S01-01"].verdict, "REJECTED")
        self.assertEqual(v1_by_id["S01-01"].reason_code, "duplicate")
        self.assertEqual(v1_by_id["S02-01"].verdict, "CONFIRMED")
        self.assertEqual(v1_by_id["S02-01"].finding_id, "F-001")
        self.assertEqual(len(updated1), 1)
        self.assertEqual(compute_score(updated1).score, 3)

        # Case 2: Both overlapping findings confirmed -> higher severity (P0) wins, P2 becomes duplicate.
        p2_low = _make_pass1("S01-01", slice_id="slice-01", file="./src/auth.py", start_line=10, end_line=12, severity="P2", category="Data_Loss", title="Lower sev")
        p2_high = _make_pass1("S02-01", slice_id="slice-02", file="src/auth.py", start_line=15, end_line=17, severity="P0", category="data-loss", title="Higher sev")
        p2_far = _make_pass1("S03-01", slice_id="slice-03", file="src/auth.py", start_line=21, end_line=22, severity="P2", category="data-loss", title="Distance 6 separate")
        updated2, validated2 = apply_pass2_verdicts(
            [p2_low, p2_high, p2_far],
            [
                Pass2Verdict(temp_id="S01-01", verdict="CONFIRMED", severity="P2"),
                Pass2Verdict(temp_id="S02-01", verdict="CONFIRMED", severity="P0"),
                Pass2Verdict(temp_id="S03-01", verdict="CONFIRMED", severity="P2"),
            ],
            prior_updates={},
            prior_state=empty_prior,
            incremental=False,
        )
        v2_by_id = {v.temp_id: v for v in validated2}
        self.assertEqual(v2_by_id["S02-01"].verdict, "CONFIRMED")
        self.assertEqual(v2_by_id["S02-01"].finding_id, "F-001")
        self.assertEqual(v2_by_id["S01-01"].verdict, "REJECTED")
        self.assertEqual(v2_by_id["S01-01"].reason_code, "duplicate")
        self.assertIsNone(v2_by_id["S01-01"].finding_id)
        self.assertEqual(v2_by_id["S03-01"].verdict, "CONFIRMED")
        self.assertEqual(v2_by_id["S03-01"].finding_id, "F-002")
        self.assertEqual(len(updated2), 2)

        # Case 3: Equal severity -> lexicographically smaller temp_id wins even if start_line is larger.
        p3_a = _make_pass1("S01-01", file="src/auth.py", start_line=12, end_line=14, severity="P1", category="logic", title="Smaller temp id")
        p3_b = _make_pass1("S02-01", file="src/auth.py", start_line=10, end_line=12, severity="P1", category="logic", title="Larger temp id")
        updated3, validated3 = apply_pass2_verdicts(
            [p3_a, p3_b],
            [
                Pass2Verdict(temp_id="S01-01", verdict="CONFIRMED", severity="P1"),
                Pass2Verdict(temp_id="S02-01", verdict="CONFIRMED", severity="P1"),
            ],
            prior_updates={},
            prior_state=empty_prior,
            incremental=False,
        )
        v3_by_id = {v.temp_id: v for v in validated3}
        self.assertEqual(v3_by_id["S01-01"].verdict, "CONFIRMED")
        self.assertEqual(v3_by_id["S01-01"].finding_id, "F-001")
        self.assertEqual(v3_by_id["S02-01"].verdict, "REJECTED")
        self.assertEqual(v3_by_id["S02-01"].reason_code, "duplicate")
        self.assertEqual(len(updated3), 1)


class TestScoringAndAutoApprove(unittest.TestCase):
    def test_outside_diff_p0_p1_block_5_of_5_while_p2_is_advisory(self) -> None:
        p2_out = _make_finding("F-001", severity="P2", diff_scope="outside_diff")
        res_p2 = compute_score([p2_out])
        self.assertEqual(res_p2.score, 5)
        self.assertTrue(res_p2.merge_allowed)
        self.assertEqual(res_p2.advisory_count, 1)
        self.assertEqual(res_p2.blocking_counts, {"P0": 0, "P1": 0, "P2": 0})

        p1_out = _make_finding("F-002", severity="P1", diff_scope="outside_diff")
        res_p1 = compute_score([p1_out, p2_out])
        self.assertEqual(res_p1.score, 3)
        self.assertFalse(res_p1.merge_allowed)
        self.assertEqual(res_p1.blocking_counts["P1"], 1)
        self.assertEqual(res_p1.advisory_count, 1)

        p0_out = _make_finding("F-003", severity="P0", category="crash", diff_scope="outside_diff")
        res_p0 = compute_score([p0_out])
        self.assertEqual(res_p0.score, 2)
        self.assertFalse(res_p0.merge_allowed)
        self.assertEqual(res_p0.blocking_counts["P0"], 1)

    def test_scoring_table_all_tiers_1_through_5(self) -> None:
        # Tier 1: security P0, data-loss P0, data_loss P0, or >= 2 P0
        self.assertEqual(
            compute_score([_make_finding("F-1", severity="P0", category="security")]).score, 1
        )
        self.assertEqual(
            compute_score([_make_finding("F-1", severity="P0", category="data-loss")]).score, 1
        )
        self.assertEqual(
            compute_score([_make_finding("F-1", severity="P0", category="data_loss")]).score, 1
        )
        self.assertEqual(
            compute_score([
                _make_finding("F-1", severity="P0", category="crash"),
                _make_finding("F-2", severity="P0", category="deadlock"),
            ]).score,
            1,
        )

        # Tier 2: 1 non-security/data-loss P0 (incl. author_disputed_p0) or >= 3 P1
        t2_p0 = compute_score([
            _make_finding("F-1", severity="P0", category="crash", status="author_disputed_p0")
        ])
        self.assertEqual(t2_p0.score, 2)
        self.assertFalse(t2_p0.merge_allowed)
        t2_p1 = compute_score([
            _make_finding("F-1", severity="P1"),
            _make_finding("F-2", severity="P1"),
            _make_finding("F-3", severity="P1"),
        ])
        self.assertEqual(t2_p1.score, 2)
        self.assertFalse(t2_p1.merge_allowed)

        # Tier 3: 1-2 P1 (0 P0)
        self.assertEqual(compute_score([_make_finding("F-1", severity="P1")]).score, 3)
        self.assertEqual(
            compute_score([_make_finding("F-1", severity="P1"), _make_finding("F-2", severity="P1")]).score,
            3,
        )

        # Tier 4: >= 1 blocking P2 (0 P0, 0 P1)
        t4 = compute_score([_make_finding("F-1", severity="P2", diff_scope="in_diff")])
        self.assertEqual(t4.score, 4)
        self.assertFalse(t4.merge_allowed)

        # Tier 5: 0 blocking unresolved findings (addressed/dismissed ignored)
        t5 = compute_score([
            _make_finding("F-1", severity="P0", category="security", status="addressed"),
            _make_finding("F-2", severity="P1", status="dismissed"),
        ])
        self.assertEqual(t5.score, 5)
        self.assertTrue(t5.merge_allowed)
        self.assertEqual(t5.verdict, "Production ready — merge allowed")

    def test_rename_from_excluded_path_blocks_auto_approve(self) -> None:
        pr = _make_pr()
        score5 = compute_score([])
        cfg = AutoApproveConfig(enabled=True, max_risk="CRITICAL", exclude_paths=["db/migrations"])
        # Both old_path ("db/migrations/001.sql") and new_path ("scripts/legacy_001.sql") included
        decision = evaluate_auto_approve(
            score5,
            pr,
            pr.head_sha,
            ["db/migrations/001.sql", "scripts/legacy_001.sql"],
            "LOW",
            cfg,
            SCMCapabilities(),
            [],
        )
        self.assertFalse(decision.should_approve)
        self.assertTrue(any("db/migrations/001.sql" in r for r in decision.reasons))

        # Similar-prefix sibling directory must NOT be falsely blocked
        ok = evaluate_auto_approve(
            score5,
            pr,
            pr.head_sha,
            ["db/migrations_notes/readme.md"],
            "LOW",
            cfg,
            SCMCapabilities(),
            [],
        )
        self.assertTrue(ok.should_approve)

    def test_auto_approve_blocks_on_draft_moved_head_risk_ceiling_or_no_capability(self) -> None:
        score5 = compute_score([])
        cfg = AutoApproveConfig(enabled=True, max_risk="MEDIUM", exclude_paths=["src/auth/**"])
        pr_open = _make_pr(state="OPEN", is_draft=False, head_sha="sha_a")

        # Clean baseline passes
        self.assertTrue(
            evaluate_auto_approve(
                score5, pr_open, "sha_a", ["src/app.py"], "MEDIUM", cfg, SCMCapabilities(), []
            ).should_approve
        )

        # Disabled in config
        self.assertFalse(
            evaluate_auto_approve(
                score5,
                pr_open,
                "sha_a",
                ["src/app.py"],
                "LOW",
                AutoApproveConfig(enabled=False),
                SCMCapabilities(),
                [],
            ).should_approve
        )

        # Closed PR
        self.assertFalse(
            evaluate_auto_approve(
                score5,
                _make_pr(state="CLOSED", head_sha="sha_a"),
                "sha_a",
                ["src/app.py"],
                "LOW",
                cfg,
                SCMCapabilities(),
                [],
            ).should_approve
        )

        # Draft PR
        self.assertFalse(
            evaluate_auto_approve(
                score5,
                _make_pr(is_draft=True, head_sha="sha_a"),
                "sha_a",
                ["src/app.py"],
                "LOW",
                cfg,
                SCMCapabilities(),
                [],
            ).should_approve
        )

        # Head SHA moved
        self.assertFalse(
            evaluate_auto_approve(
                score5, pr_open, "sha_b", ["src/app.py"], "LOW", cfg, SCMCapabilities(), []
            ).should_approve
        )

        # Risk ceiling exceeded
        self.assertFalse(
            evaluate_auto_approve(
                score5, pr_open, "sha_a", ["src/app.py"], "HIGH", cfg, SCMCapabilities(), []
            ).should_approve
        )

        # Unknown risk level fails closed
        self.assertFalse(
            evaluate_auto_approve(
                score5, pr_open, "sha_a", ["src/app.py"], "UNKNOWN", cfg, SCMCapabilities(), []
            ).should_approve
        )

        # No approve capability
        self.assertFalse(
            evaluate_auto_approve(
                score5,
                pr_open,
                "sha_a",
                ["src/app.py"],
                "LOW",
                cfg,
                SCMCapabilities(supports_approve=False),
                [],
            ).should_approve
        )

        # Score below 5
        score4 = compute_score([_make_finding("F-1", severity="P2")])
        self.assertFalse(
            evaluate_auto_approve(
                score4, pr_open, "sha_a", ["src/app.py"], "LOW", cfg, SCMCapabilities(), []
            ).should_approve
        )


if __name__ == "__main__":
    unittest.main()
