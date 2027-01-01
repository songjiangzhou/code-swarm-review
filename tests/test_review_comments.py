"""Unit tests for L2 pure review comment triage and resolution guards."""

from __future__ import annotations

import unittest

from core.fingerprints import encode_finding_tag, encode_state_tag
from core.models import PRComment, PRInfo, Reaction, ReviewThread
from core.review_comments import (
    extract_review_items,
    format_dismiss_reply_body,
    normalize_vote,
    validate_resolution_targets,
    validate_triage_decisions,
)


def _sample_pr() -> PRInfo:
    return PRInfo(
        id="42",
        number=42,
        title="Refactor auth",
        body="Updates token guard",
        url="https://github.com/octo/repo/pull/42",
        state="OPEN",
        is_draft=False,
        author_login="alice",
        base_branch="main",
        head_branch="feat/auth",
        base_sha="1111111111111111111111111111111111111111",
        head_sha="2222222222222222222222222222222222222222",
    )


class TestReviewCommentsEngine(unittest.TestCase):
    def test_normalize_vote_accepts_aliases_and_rejects_invalid(self) -> None:
        for raw in ("up", "UP", "+1", "thumbs_up", "THUMBS_UP", "👍"):
            self.assertEqual(normalize_vote(raw), "up")
        for raw in ("down", "DOWN", "-1", "thumbs_down", "THUMBS_DOWN", "👎"):
            self.assertEqual(normalize_vote(raw), "down")
        for bad in ("", "   ", "maybe", "approve", "0", "heart"):
            with self.assertRaises(ValueError):
                normalize_vote(bad)

    def test_extract_review_items_filters_resolved_csr_and_folded_comments(self) -> None:
        pr = _sample_pr()
        tag_inline = encode_finding_tag(
            "F-001", "aabbccddeeff", "P1", "null-safety", "in_diff", 1
        )
        tag_folded = encode_finding_tag(
            "F-002", "112233445566", "P2", "style", "outside_diff", 1,
            file_path="src/caller.py", start_line=15, end_line=18,
        )
        threads = [
            ReviewThread(
                id="PRRT_b",
                path="src/z.py",
                line=20,
                start_line=18,
                is_resolved=False,
                comments=[
                    PRComment(
                        id="PRRC_2",
                        author_login="bob",
                        body="Human reviewer comment",
                        reactions=[Reaction(content="+1", user_login="alice")],
                    ),
                    PRComment(
                        id="PRRC_2_reply",
                        author_login="alice",
                        body="Will take a look",
                    ),
                    PRComment(
                        id="PRRC_2_meta",
                        author_login="csr-bot",
                        body=encode_state_tag(1, pr.head_sha, 3, ["F-001"]),
                    ),
                ],
            ),
            ReviewThread(
                id="PRRT_a",
                path="src/a.py",
                line=10,
                start_line=10,
                is_resolved=False,
                comments=[
                    PRComment(
                        id="PRRC_1",
                        author_login="csr-bot",
                        body=f"Missing guard\n{tag_inline}",
                        reactions=[
                            Reaction(content="-1", user_login="alice"),
                            Reaction(content="THUMBS_UP", user_login="carol"),
                        ],
                    )
                ],
            ),
            ReviewThread(
                id="PRRT_done",
                path="src/done.py",
                line=5,
                is_resolved=True,
                comments=[
                    PRComment(id="PRRC_done", author_login="bob", body="Already fixed")
                ],
            ),
        ]
        pr_comments = [
            PRComment(
                id="c-folded",
                author_login="csr-bot",
                body=f"Outside diff finding\n{tag_folded}",
            ),
            PRComment(
                id="c-summary",
                author_login="csr-bot",
                body=f"{encode_state_tag(1, pr.head_sha, 3, ['F-001', 'F-002'])}\n{tag_inline}",
            ),
        ]

        items = extract_review_items(pr, pr_comments, threads)
        # Sorted stably by (file, start_line, line, id): src/a.py, src/caller.py, src/z.py
        self.assertEqual([i["item_id"] for i in items], ["T-001", "T-002", "T-003"])
        self.assertEqual([i["file"] for i in items], ["src/a.py", "src/caller.py", "src/z.py"])
        self.assertEqual(items[0]["kind"], "review_thread")
        self.assertEqual(items[0]["thread_id"], "PRRT_a")
        self.assertEqual(items[0]["csr_finding"]["finding_id"], "F-001")
        self.assertEqual(items[0]["thumbs_up"], 1)
        self.assertEqual(items[0]["thumbs_down"], 1)

        self.assertEqual(items[1]["kind"], "pr_comment")
        self.assertIsNone(items[1]["thread_id"])
        self.assertEqual(items[1]["comment_id"], "c-folded")
        self.assertEqual(items[1]["csr_finding"]["finding_id"], "F-002")

        # Metadata comment filtered out of replies on human thread
        self.assertEqual(len(items[2]["replies"]), 1)
        self.assertEqual(items[2]["replies"][0]["body"], "Will take a look")
        self.assertIsNone(items[2]["csr_finding"])

        # include_resolved=True includes PRRT_done
        all_items = extract_review_items(pr, pr_comments, threads, include_resolved=True)
        self.assertEqual(len(all_items), 4)
        self.assertTrue(any(i["thread_id"] == "PRRT_done" and i["is_resolved"] for i in all_items))

        # csr_only=True excludes human-only thread
        csr_items = extract_review_items(pr, pr_comments, threads, csr_only=True)
        self.assertEqual([i["file"] for i in csr_items], ["src/a.py", "src/caller.py"])

    def test_validate_triage_decisions_enforces_authoritative_ids_and_uniqueness(self) -> None:
        items = [
            {
                "item_id": "T-001",
                "kind": "review_thread",
                "thread_id": "PRRT_real",
                "comment_id": "PRRC_real",
                "file": "src/a.py",
                "start_line": 10,
                "line": 10,
                "is_resolved": False,
                "csr_finding": None,
            }
        ]
        # Forged thread_id/comment_id in decision input must be overwritten with authoritative values.
        validated = validate_triage_decisions(
            items,
            [
                {
                    "item_id": "T-001",
                    "thread_id": "PRRT_forged",
                    "comment_id": "PRRC_forged",
                    "vote": "+1",
                    "reason": "Valid bug",
                    "reply_body": "Will fix",
                }
            ],
        )
        self.assertEqual(len(validated), 1)
        self.assertEqual(validated[0]["vote"], "up")
        self.assertEqual(validated[0]["thread_id"], "PRRT_real")
        self.assertEqual(validated[0]["comment_id"], "PRRC_real")
        self.assertEqual(validated[0]["reason"], "Valid bug")
        self.assertEqual(validated[0]["reply_body"], "Will fix")

        # Duplicate item_id or unknown item_id raises ValueError.
        with self.assertRaises(ValueError):
            validate_triage_decisions(
                items,
                [{"item_id": "T-001", "vote": "up"}, {"item_id": "T-001", "vote": "down"}],
            )
        with self.assertRaises(ValueError):
            validate_triage_decisions(items, [{"item_id": "T-999", "vote": "up"}])

    def test_validate_resolution_targets_guards_against_downvoted_and_unvoted_items(self) -> None:
        items = [
            {
                "item_id": "T-001",
                "kind": "review_thread",
                "thread_id": "PRRT_1",
                "comment_id": "PRRC_1",
                "is_resolved": False,
            },
            {
                "item_id": "T-002",
                "kind": "review_thread",
                "thread_id": "PRRT_2",
                "comment_id": "PRRC_2",
                "is_resolved": False,
            },
            {
                "item_id": "T-003",
                "kind": "review_thread",
                "thread_id": "PRRT_3",
                "comment_id": "PRRC_3",
                "is_resolved": False,
            },
            {
                "item_id": "T-004",
                "kind": "review_thread",
                "thread_id": "PRRT_4",
                "comment_id": "PRRC_4",
                "is_resolved": True,
            },
        ]
        decisions = [
            {"item_id": "T-001", "vote": "up"},
            {"item_id": "T-002", "vote": "down"},
            {"item_id": "T-004", "vote": "up"},
        ]
        approved, skipped, rejected = validate_resolution_targets(
            items,
            decisions,
            [
                {"item_id": "T-001", "reply_body": "Fixed in abc123"},
                {"item_id": "T-001", "reply_body": "Duplicate ignored"},
                "T-002",
                "T-003",
                "T-004",
                "T-999",
            ],
        )
        self.assertEqual([t["item_id"] for t in approved], ["T-001"])
        self.assertEqual(approved[0]["reply_body"], "Fixed in abc123")
        self.assertEqual([t["item_id"] for t in skipped], ["T-004"])
        self.assertEqual(
            {(r["item_id"], r["reason"]) for r in rejected},
            {
                ("T-002", "not_upvoted"),
                ("T-003", "not_upvoted"),
                ("T-999", "unknown_item_id"),
            },
        )

    def test_extract_review_items_includes_folded_summary_findings_and_uses_state_open_ids(
        self,
    ) -> None:
        pr = _sample_pr()
        tag_open = encode_finding_tag(
            "F-001",
            "aabbccddeeff",
            "P1",
            "null-safety",
            "in_diff",
            1,
            file_path="src/auth.py",
            start_line=10,
            end_line=12,
        )
        tag_closed = encode_finding_tag(
            "F-002",
            "112233445566",
            "P2",
            "style",
            "in_diff",
            1,
            file_path="src/old.py",
            start_line=5,
            end_line=6,
        )
        summary_body = (
            "### 行内问题\n"
            f"- F-001\n{tag_open}\n"
            f"- F-002\n{tag_closed}\n"
            f"{encode_state_tag(1, pr.head_sha, 3, ['F-001'], addressed_ids=['F-002'])}"
        )
        pr_comments = [
            PRComment(
                id="c-summary",
                author_login="csr-bot",
                body=summary_body,
                created_at="2026-12-27T10:00:00Z",
            )
        ]

        # When supports_inline_comments=False, threads=[] and findings live in the summary comment.
        open_items = extract_review_items(pr, pr_comments, [])
        self.assertEqual(len(open_items), 1)
        self.assertEqual(open_items[0]["csr_finding"]["finding_id"], "F-001")
        self.assertEqual(open_items[0]["file"], "src/auth.py")
        self.assertFalse(open_items[0]["is_resolved"])
        self.assertTrue(open_items[0]["shared_comment"])

        # include_resolved=True surfaces F-002 as resolved.
        all_items = extract_review_items(pr, pr_comments, [], include_resolved=True)
        self.assertEqual(len(all_items), 2)
        by_fid = {i["csr_finding"]["finding_id"]: i for i in all_items}
        self.assertFalse(by_fid["F-001"]["is_resolved"])
        self.assertTrue(by_fid["F-002"]["is_resolved"])

    def test_extract_review_items_prefers_latest_folded_comment_regardless_of_order(self) -> None:
        pr = _sample_pr()
        tag_r1 = encode_finding_tag(
            "F-001", "aabbccddeeff", "P1", "null-safety", "in_diff", 1,
            file_path="src/auth.py", start_line=10, end_line=12,
        )
        tag_r2 = encode_finding_tag(
            "F-001", "aabbccddeeff", "P1", "null-safety", "in_diff", 2,
            file_path="src/auth.py", start_line=10, end_line=12,
        )
        c_old = PRComment(
            id="c-summary-r1",
            author_login="csr-bot",
            body=f"Round 1\n{tag_r1}\n{encode_state_tag(1, pr.head_sha, 3, ['F-001'])}",
            created_at="2026-12-27T09:00:00Z",
        )
        c_new = PRComment(
            id="c-summary-r2",
            author_login="csr-bot",
            body=f"Round 2\n{tag_r2}\n{encode_state_tag(2, pr.head_sha, 3, ['F-001'])}",
            created_at="2026-12-27T11:00:00Z",
        )

        forward = extract_review_items(pr, [c_old, c_new], [])
        reverse = extract_review_items(pr, [c_new, c_old], [])
        self.assertEqual(len(forward), 1)
        self.assertEqual(forward[0]["comment_id"], "c-summary-r2")
        self.assertEqual(forward[0]["created_at"], "2026-12-27T11:00:00Z")
        self.assertEqual(forward, reverse)

    def test_format_dismiss_reply_body_formats_csr_and_non_csr_items(self) -> None:
        csr_p1 = {"finding_id": "F-001", "severity": "P1"}
        csr_p2 = {"finding_id": "F-002", "severity": "P2"}

        self.assertEqual(
            format_dismiss_reply_body(None, "上游已校验\n无需重复", csr_p1),
            "dismiss F-001: 上游已校验 无需重复",
        )
        self.assertEqual(
            format_dismiss_reply_body("dismiss F-001: 已有前置守卫", "ignored", csr_p1),
            "dismiss F-001: 已有前置守卫",
        )
        self.assertEqual(
            format_dismiss_reply_body(None, "", csr_p2),
            "dismiss F-002: 作者标记不采纳",
        )
        self.assertEqual(
            format_dismiss_reply_body("保持现有命名一致", "fallback", None),
            "保持现有命名一致",
        )
        self.assertEqual(
            format_dismiss_reply_body(None, "", None),
            "作者标记不采纳",
        )

    def test_format_dismiss_reply_body_rejects_foreign_or_non_csr_dismiss_commands(self) -> None:
        csr_p1 = {"finding_id": "F-002", "severity": "P1"}

        # Case-insensitive self-ID dismiss command is allowed.
        self.assertEqual(
            format_dismiss_reply_body("dismiss f-002: 上游已有守卫", "ignored", csr_p1),
            "dismiss f-002: 上游已有守卫",
        )

        # CSR reply containing another finding ID must be rejected.
        with self.assertRaises(ValueError):
            format_dismiss_reply_body(
                "dismiss F-002: 理由\ndismiss F-001: 顺带消掉",
                "ignored",
                csr_p1,
            )

        # Non-CSR item carrying any dismiss command must be rejected.
        with self.assertRaises(ValueError):
            format_dismiss_reply_body("dismiss F-001: 非 CSR 评论夹带驳回", "ignored", None)
        with self.assertRaises(ValueError):
            format_dismiss_reply_body(None, "dismiss F-001: 通过 reason 夹带驳回", None)


if __name__ == "__main__":
    unittest.main()
