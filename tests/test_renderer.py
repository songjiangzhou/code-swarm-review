"""Unit tests for Greptile-style Markdown renderer and capability degradation."""

from __future__ import annotations

import unittest

from core.fingerprints import (
    has_outside_diff_tag,
    parse_finding_tags,
    parse_state_tag,
)
from core.models import PRComment, PRInfo, SCMCapabilities, ScoreResult, TrackedFinding
from core.renderer import (
    render_inline_comments,
    render_outside_diff_markdown,
    render_summary_markdown,
)
from core.state import sync_review_state


def _make_pr(head_sha: str = "abc1234567890def") -> PRInfo:
    return PRInfo(
        id="42",
        number=42,
        title="Refactor token refresh",
        body="Improves session refresh concurrency.",
        url="https://example.com/org/repo/pull/42",
        state="OPEN",
        is_draft=False,
        author_login="alice",
        base_branch="main",
        head_branch="feat/refresh",
        base_sha="base000011112222",
        head_sha=head_sha,
    )


def _make_finding(
    finding_id: str = "F-001",
    *,
    fp: str = "deadbeef1234",
    file: str = "src/auth.py",
    start_line: int = 10,
    end_line: int = 14,
    severity: str = "P1",
    category: str = "concurrency",
    title: str = "Race condition in token refresh",
    claim: str = "Concurrent requests may trigger duplicate refreshes.",
    diff_scope: str = "in_diff",
    status: str = "open",
    round_introduced: int = 1,
    suggested_fix: str = "Guard refresh with an async lock.",
    suggested_fix_code: str | None = None,
    comment_url: str | None = None,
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
        suggested_fix=suggested_fix,
        suggested_fix_code=suggested_fix_code,
        comment_url=comment_url,
    )


class RendererTest(unittest.TestCase):
    def test_summary_renders_score_findings_mermaid_footer_and_parseable_state_tag(self) -> None:
        pr = _make_pr(head_sha="9f8e7d6c5b4a3210")
        score = ScoreResult(
            score=2,
            verdict="Significant bugs — needs rework",
            merge_allowed=False,
            blocking_counts={"P0": 1, "P1": 1, "P2": 1},
            advisory_count=0,
        )
        # Deliberately pass unsorted findings (P2, P0, P1) + one addressed finding.
        f_p2 = _make_finding(
            "F-003",
            fp="fp3333333333",
            file="src/ui.py",
            start_line=40,
            end_line=42,
            severity="P2",
            category="style",
            title="Unused helper import",
        )
        f_p0 = _make_finding(
            "F-001",
            fp="fp1111111111",
            file="src/auth.py",
            start_line=12,
            end_line=18,
            severity="P0",
            category="security",
            title="Signature bypass on empty header",
            comment_url="https://example.com/org/repo/pull/42#discussion_r1",
        )
        f_p1 = _make_finding(
            "F-002",
            fp="fp2222222222",
            file="src/session.py",
            start_line=25,
            end_line=25,
            severity="P1",
            category="concurrency",
            title="Lock not released on timeout",
            status="still_open",
        )
        f_addressed = _make_finding(
            "F-000",
            fp="fp0000000000",
            severity="P1",
            status="addressed",
            title="Already fixed bug",
        )

        mermaid = "sequenceDiagram\n    Client->>Auth: refreshToken()\n    Auth-->>Client: 200 OK"
        md = render_summary_markdown(
            pr_info=pr,
            round_num=2,
            score_result=score,
            open_findings=[f_p2, f_p0, f_p1, f_addressed],
            resolved_count=1,
            total_count=4,
            pr_summary_text="Adds token refresh retry and updates session store.",
            checked_slices=["slice-01 (src/auth.py)", "slice-02 (src/session.py)"],
            mermaid_diagram=mermaid,
            capabilities=SCMCapabilities(),
            warnings=["Oversized hunk in src/legacy.py was summarized."],
            strictness=1,
        )

        self.assertIn("### Confidence Score: 2/5", md)
        self.assertIn("Significant bugs — needs rework", md)
        self.assertIn("#### Findings", md)
        self.assertNotIn("Already fixed bug", md)
        self.assertIn("#### Summary", md)
        self.assertIn("Adds token refresh retry and updates session store.", md)
        self.assertIn("```mermaid", md)
        self.assertIn("Client->>Auth: refreshToken()", md)
        self.assertIn("Reviews (2) | Last reviewed commit: 9f8e7d6 | Resolved: 1/4", md)
        self.assertIn("Oversized hunk in src/legacy.py was summarized.", md)
        self.assertIn("https://example.com/org/repo/pull/42#discussion_r1", md)

        # Verify P0 -> P1 -> P2 ordering in Findings list.
        idx_p0 = md.index("F-001")
        idx_p1 = md.index("F-002")
        idx_p2 = md.index("F-003")
        self.assertLess(idx_p0, idx_p1)
        self.assertLess(idx_p1, idx_p2)

        state = parse_state_tag(md)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["round"], 2)
        self.assertEqual(state["commit"], "9f8e7d6c5b4a3210")
        self.assertEqual(state["score"], 2)
        self.assertEqual(set(state["open_ids"]), {"F-001", "F-002", "F-003"})
        # When inline comments are supported, summary should not duplicate inline finding tags.
        self.assertEqual(parse_finding_tags(md), [])

    def test_summary_at_5_of_5_renders_what_we_checked_instead_of_findings(self) -> None:
        pr = _make_pr()
        score = ScoreResult(
            score=5,
            verdict="Production ready — merge allowed",
            merge_allowed=True,
            blocking_counts={"P0": 0, "P1": 0, "P2": 0},
            advisory_count=1,
        )
        advisory_p2 = _make_finding(
            "F-009",
            fp="fp9999999999",
            severity="P2",
            diff_scope="outside_diff",
            title="Caller logs stale metric name",
        )

        md = render_summary_markdown(
            pr_info=pr,
            round_num=3,
            score_result=score,
            open_findings=[advisory_p2],
            resolved_count=2,
            total_count=2,
            pr_summary_text="All blocking findings resolved.",
            checked_slices=["slice-01: src/auth.py (42 lines)", "graph: 2-hop callers"],
            mermaid_diagram=None,
            capabilities=SCMCapabilities(),
        )

        self.assertIn("### Confidence Score: 5/5", md)
        self.assertIn("Production ready — merge allowed", md)
        self.assertIn("#### What we checked", md)
        self.assertNotIn("#### Findings", md)
        self.assertIn("slice-01: src/auth.py (42 lines)", md)
        self.assertIn("graph: 2-hop callers", md)
        self.assertNotIn("```mermaid", md)

        state = parse_state_tag(md)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["score"], 5)
        self.assertEqual(state["open_ids"], ["F-009"])

    def test_inline_comment_uses_suggestion_block_when_supported_and_degrades_when_false(self) -> None:
        in_diff_f = _make_finding(
            "F-002",
            fp="a1b2c3d4e5f6",
            file="src/auth.py",
            start_line=10,
            end_line=12,
            severity="P1",
            category="concurrency",
            title="Missing lock around refresh",
            suggested_fix_code="async with lock:\n    token = await refresh()",
        )
        outside_f = _make_finding(
            "F-003",
            fp="b2c3d4e5f6a1",
            diff_scope="outside_diff",
            severity="P1",
        )
        addressed_f = _make_finding(
            "F-004",
            fp="c3d4e5f6a1b2",
            diff_scope="in_diff",
            status="addressed",
        )
        backtick_f = _make_finding(
            "F-005",
            fp="d4e5f6a1b2c3",
            file="src/docs.py",
            start_line=30,
            end_line=30,
            severity="P2",
            category="docs",
            title="Broken example fence",
            suggested_fix_code='doc = """\n```python\nx = 1\n```\n"""',
        )

        supported_comments = render_inline_comments(
            [in_diff_f, outside_f, addressed_f, backtick_f],
            round_num=1,
            capabilities=SCMCapabilities(supports_inline_comments=True, supports_suggestions=True),
            strictness=1,
        )
        self.assertEqual(len(supported_comments), 2)
        c1, c2 = supported_comments
        self.assertEqual(c1.path, "src/auth.py")
        self.assertEqual(c1.start_line, 10)
        self.assertEqual(c1.line, 12)
        self.assertIn("**[P1 High]**", c1.body)
        self.assertIn("concurrency", c1.body)
        self.assertIn("```suggestion\nasync with lock:\n    token = await refresh()\n```", c1.body)
        tags1 = parse_finding_tags(c1.body)
        self.assertEqual(len(tags1), 1)
        self.assertEqual(tags1[0]["id"], "F-002")
        self.assertEqual(tags1[0]["fp"], "a1b2c3d4e5f6")
        self.assertEqual(tags1[0]["scope"], "in_diff")

        # Backtick-safe fence: must use 4 backticks because content contains ```
        self.assertIsNone(c2.start_line)
        self.assertEqual(c2.line, 30)
        self.assertIn("**[P2 Medium]**", c2.body)
        self.assertIn("````suggestion\n", c2.body)
        self.assertIn("\n````", c2.body)

        degraded_comments = render_inline_comments(
            [in_diff_f, backtick_f],
            round_num=1,
            capabilities=SCMCapabilities(supports_inline_comments=True, supports_suggestions=False),
            strictness=1,
        )
        self.assertEqual(len(degraded_comments), 2)
        self.assertNotIn("```suggestion", degraded_comments[0].body)
        self.assertIn("```\nasync with lock:\n    token = await refresh()\n```", degraded_comments[0].body)
        self.assertNotIn("````suggestion", degraded_comments[1].body)
        self.assertIn("````\ndoc =", degraded_comments[1].body)

        # At default balanced strictness=2, only blocking P0/P1 findings post inline comments;
        # P2 findings are folded into summary Advisory Notes instead of spamming inline threads.
        balanced_comments = render_inline_comments(
            [in_diff_f, outside_f, addressed_f, backtick_f],
            round_num=1,
            capabilities=SCMCapabilities(supports_inline_comments=True, supports_suggestions=True),
            strictness=2,
        )
        self.assertEqual([c.path for c in balanced_comments], ["src/auth.py"])

        # Summary separates blocking Findings from collapsed Advisory Notes and preserves P2 tags.
        summary_md = render_summary_markdown(
            pr_info=_make_pr(),
            round_num=1,
            score_result=ScoreResult(
                score=3,
                verdict="Implementation issues — address feedback first",
                merge_allowed=False,
                blocking_counts={"P0": 0, "P1": 1, "P2": 0},
                advisory_count=1,
            ),
            open_findings=[in_diff_f, backtick_f],
            resolved_count=0,
            total_count=2,
            pr_summary_text="Balanced rendering check.",
            checked_slices=[],
            mermaid_diagram=None,
            capabilities=SCMCapabilities(supports_inline_comments=True),
            strictness=2,
        )
        self.assertIn("#### Findings", summary_md)
        self.assertIn("#### Advisory Notes", summary_md)
        self.assertIn("<summary>Non-blocking P2 advisory notes (1)</summary>", summary_md)
        self.assertLess(summary_md.index("F-002"), summary_md.index("#### Advisory Notes"))
        self.assertGreater(summary_md.index("F-005"), summary_md.index("#### Advisory Notes"))
        # Non-inline in_diff P2 advisory note retains claim, fix code, and dismiss hint.
        self.assertIn("````\ndoc =", summary_md)
        self.assertIn("dismiss <ID>: <reason>", summary_md)
        summary_tags = parse_finding_tags(summary_md)
        self.assertEqual([t["id"] for t in summary_tags], ["F-005"])

    def test_summary_folds_inline_findings_when_supports_inline_comments_false(self) -> None:
        pr = _make_pr()
        score = ScoreResult(
            score=3,
            verdict="Implementation issues — address feedback first",
            merge_allowed=False,
            blocking_counts={"P0": 0, "P1": 1, "P2": 1},
            advisory_count=0,
        )
        f1 = _make_finding(
            "F-001",
            fp="fp1111111111",
            file="src/auth.py",
            start_line=15,
            end_line=18,
            severity="P1",
            category="concurrency",
            title="Missing refresh lock",
            suggested_fix_code="with lock:\n    refresh()",
        )
        f2 = _make_finding(
            "F-002",
            fp="fp2222222222",
            file="src/api.py",
            start_line=44,
            end_line=44,
            severity="P2",
            category="validation",
            title="Check empty payload",
        )
        f_out = _make_finding(
            "F-003",
            fp="fp3333333333",
            file="src/caller.py",
            severity="P1",
            diff_scope="outside_diff",
            title="Caller ignores None return",
        )

        caps = SCMCapabilities(supports_inline_comments=False, supports_suggestions=False)
        self.assertEqual(render_inline_comments([f1, f2, f_out], round_num=1, capabilities=caps), [])

        md = render_summary_markdown(
            pr_info=pr,
            round_num=1,
            score_result=score,
            open_findings=[f1, f2, f_out],
            resolved_count=0,
            total_count=3,
            pr_summary_text="Updates auth refresh.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps,
        )

        self.assertIn("dismiss <ID>: <reason>", md)
        self.assertIn("src/auth.py", md)
        self.assertIn("src/api.py", md)
        self.assertIn("```\nwith lock:\n    refresh()\n```", md)

        tags = parse_finding_tags(md)
        tag_ids = {t["id"] for t in tags}
        # Only in_diff findings are folded into the summary; outside_diff goes to Outside-Diff comment.
        self.assertEqual(tag_ids, {"F-001", "F-002"})

        # Round-trip compatibility with sync_review_state on intranet platforms without inline threads.
        synced = sync_review_state(
            pr_info=pr,
            pr_comments=[PRComment(id="c1", author_login="bot", body=md, created_at="2026-12-24T01:00:00Z")],
            threads=[],
        )
        self.assertEqual(synced.round, 1)
        self.assertEqual({f.id for f in synced.findings}, {"F-001", "F-002"})

    def test_outside_diff_comment_includes_dismiss_syntax_hint_and_finding_tags(self) -> None:
        self.assertIsNone(render_outside_diff_markdown([], round_num=1))

        cleared_existing = render_outside_diff_markdown(
            [], round_num=2, has_existing_comment=True
        )
        self.assertIsNotNone(cleared_existing)
        assert cleared_existing is not None
        self.assertIn("All previously flagged outside-diff findings have been resolved or dismissed.", cleared_existing)
        self.assertTrue(has_outside_diff_tag(cleared_existing))

        closed_only = _make_finding(
            "F-010",
            fp="outclosed001",
            file="src/worker.py",
            start_line=12,
            end_line=15,
            diff_scope="outside_diff",
            status="addressed",
        )
        cleared_with_tag = render_outside_diff_markdown([closed_only], round_num=2)
        self.assertIsNotNone(cleared_with_tag)
        assert cleared_with_tag is not None
        self.assertIn("All previously flagged outside-diff findings have been resolved or dismissed.", cleared_with_tag)
        self.assertTrue(has_outside_diff_tag(cleared_with_tag))
        closed_tags = parse_finding_tags(cleared_with_tag)
        self.assertEqual(len(closed_tags), 1)
        self.assertEqual(closed_tags[0]["id"], "F-010")
        self.assertEqual(closed_tags[0]["file"], "src/worker.py")
        self.assertEqual(closed_tags[0]["start_line"], 12)
        self.assertEqual(closed_tags[0]["end_line"], 15)

        f_p2 = _make_finding(
            "F-011",
            fp="outp22222222",
            file="src/legacy.py",
            start_line=88,
            end_line=90,
            severity="P2",
            category="cleanup",
            title="Stale fallback branch",
            diff_scope="outside_diff",
        )
        f_p0 = _make_finding(
            "F-010",
            fp="outp00000000",
            file="src/worker.py",
            start_line=12,
            end_line=12,
            severity="P0",
            category="correctness",
            title="Unmodified caller passes removed arg",
            claim="Worker still invokes refresh(force=True) which was removed.",
            diff_scope="outside_diff",
            round_introduced=1,
            suggested_fix_code="```call\nrefresh()\n```",
        )

        md = render_outside_diff_markdown([f_p2, f_p0], round_num=2)
        self.assertIsNotNone(md)
        assert md is not None
        self.assertTrue(has_outside_diff_tag(md))
        self.assertIn("<!-- csr:outside-diff version=1 -->", md)
        self.assertIn("dismiss <ID>: <reason>", md)
        self.assertIn("**[P0 Critical]**", md)
        self.assertIn("**[P2 Medium]**", md)
        self.assertIn("````\n```call\nrefresh()\n```\n````", md)

        # P0 must appear before P2.
        self.assertLess(md.index("F-010"), md.index("F-011"))

        tags = parse_finding_tags(md)
        self.assertEqual(len(tags), 2)
        self.assertEqual(tags[0]["id"], "F-010")
        self.assertEqual(tags[0]["scope"], "outside_diff")
        self.assertEqual(tags[0]["round"], 1)
        self.assertEqual(tags[1]["id"], "F-011")
        self.assertEqual(tags[1]["severity"], "P2")

        # When open and closed outside-diff findings coexist, closed tag is preserved at bottom.
        mixed = render_outside_diff_markdown([f_p0, closed_only.from_dict({**closed_only.to_dict(), "id": "F-012", "fp": "outclosed002"})], round_num=2)
        self.assertIsNotNone(mixed)
        assert mixed is not None
        mixed_tags = {t["id"]: t for t in parse_finding_tags(mixed)}
        self.assertEqual(set(mixed_tags), {"F-010", "F-012"})
        self.assertEqual(mixed_tags["F-012"]["file"], "src/worker.py")

    def test_summary_preserves_closed_in_diff_tags_when_inline_unsupported(self) -> None:
        pr = _make_pr(head_sha="sha2222")
        caps = SCMCapabilities(supports_inline_comments=False, supports_suggestions=False)
        f_dismissed = _make_finding(
            "F-001",
            fp="fp_dis_1",
            file="src/my file.py",
            start_line=7,
            end_line=9,
            severity="P1",
            status="dismissed",
            round_introduced=1,
        )
        f_addressed = _make_finding(
            "F-002",
            fp="fp_add_2",
            file="src/auth.py",
            start_line=20,
            end_line=22,
            severity="P0",
            status="addressed",
            round_introduced=1,
        )
        f_out_closed = _make_finding(
            "F-003",
            fp="fp_out_3",
            file="src/caller.py",
            diff_scope="outside_diff",
            status="addressed",
            round_introduced=1,
        )
        score5 = ScoreResult(
            score=5,
            verdict="Production ready — merge allowed",
            merge_allowed=True,
            blocking_counts={"P0": 0, "P1": 0, "P2": 0},
        )
        md5 = render_summary_markdown(
            pr_info=pr,
            round_num=2,
            score_result=score5,
            open_findings=[],
            resolved_count=3,
            total_count=3,
            pr_summary_text="All resolved.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps,
            dismissed_ids=["F-001"],
            addressed_ids=["F-002", "F-003"],
            round_history={1: "sha1111", 2: "sha2222"},
            all_findings=[f_dismissed, f_addressed, f_out_closed],
        )
        tags5 = {t["id"]: t for t in parse_finding_tags(md5)}
        self.assertEqual(set(tags5), {"F-001", "F-002"})
        self.assertEqual(tags5["F-001"]["file"], "src/my file.py")
        self.assertEqual(tags5["F-001"]["start_line"], 7)
        self.assertEqual(tags5["F-001"]["end_line"], 9)

        synced = sync_review_state(
            pr,
            [PRComment(id="sum", author_login="bot", body=md5, created_at="2026-12-24T02:00:00Z")],
            [],
        )
        by_id = {f.id: f for f in synced.findings}
        self.assertEqual(by_id["F-001"].status, "dismissed")
        self.assertEqual(by_id["F-001"].fp, "fp_dis_1")
        self.assertEqual(by_id["F-001"].file, "src/my file.py")
        self.assertEqual(by_id["F-002"].status, "addressed")

        # Also preserved when score < 5 alongside an open in_diff finding without duplicating IDs.
        f_open = _make_finding("F-004", fp="fp_open_4", file="src/api.py", start_line=3, end_line=4, severity="P1")
        score3 = ScoreResult(
            score=3,
            verdict="Implementation issues — address feedback first",
            merge_allowed=False,
            blocking_counts={"P0": 0, "P1": 1, "P2": 0},
        )
        md3 = render_summary_markdown(
            pr_info=pr,
            round_num=2,
            score_result=score3,
            open_findings=[f_open, f_dismissed],
            resolved_count=1,
            total_count=2,
            pr_summary_text="One left.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps,
        )
        parsed_ids = [t["id"] for t in parse_finding_tags(md3)]
        self.assertEqual(sorted(parsed_ids), ["F-001", "F-004"])

    def test_edge_cases_disputed_p0_prefenced_mermaid_and_spaced_category(self) -> None:
        pr = _make_pr()
        score = ScoreResult(
            score=2,
            verdict="Significant bugs — needs rework",
            merge_allowed=False,
            blocking_counts={"P0": 1, "P1": 0, "P2": 0},
        )
        disputed = _make_finding(
            "F-020",
            fp="disputed0001",
            severity="P0",
            category="error handling",
            status="author_disputed_p0",
            title="Unhandled panic on malformed JWT",
            claim="Panics when padding is invalid.",
            suggested_fix="",
        )

        inline = render_inline_comments([disputed], round_num=2, capabilities=SCMCapabilities())
        self.assertEqual(len(inline), 1)
        self.assertIn("Author-disputed P0", inline[0].body)
        tags = parse_finding_tags(inline[0].body)
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]["category"], "error-handling")

        prefenced_mermaid = "```mermaid\nflowchart LR\n    A --> B\n```"
        summary = render_summary_markdown(
            pr_info=pr,
            round_num=2,
            score_result=score,
            open_findings=[disputed],
            resolved_count=0,
            total_count=1,
            pr_summary_text="",
            checked_slices=[],
            mermaid_diagram=prefenced_mermaid,
            capabilities=SCMCapabilities(),
        )
        self.assertIn("author-disputed P0", summary)
        self.assertEqual(summary.count("```mermaid"), 1)
        state = parse_state_tag(summary)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["open_ids"], ["F-020"])

    def test_renderer_tag_escape_folded_suggestions_all_findings_state_and_reversed_lines(self) -> None:
        pr = _make_pr(head_sha="abc12345")
        # Category containing "---->>" must not collapse to "-->" and crash encode_finding_tag
        tricky = _make_finding(
            "F-030",
            fp="fp3030303030",
            file="src/edge.py",
            start_line=20,
            end_line=15,
            severity="P1",
            category="---->>",
            suggested_fix_code="return True",
        )
        inline = render_inline_comments([tricky], round_num=1, capabilities=SCMCapabilities())
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0].start_line, 15)
        self.assertEqual(inline[0].line, 20)
        tags = parse_finding_tags(inline[0].body)
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]["start_line"], 15)
        self.assertEqual(tags[0]["end_line"], 20)

        # Folded summary comments must degrade ```suggestion blocks even when supports_suggestions=True
        caps_folded = SCMCapabilities(supports_inline_comments=False, supports_suggestions=True)
        dismissed_f = _make_finding(
            "F-029",
            fp="fp2929292929",
            status="dismissed",
            diff_scope="in_diff",
        )
        score3 = ScoreResult(
            score=3,
            verdict="Implementation issues — address feedback first",
            merge_allowed=False,
            blocking_counts={"P0": 0, "P1": 1, "P2": 0},
        )
        folded_md = render_summary_markdown(
            pr_info=pr,
            round_num=2,
            score_result=score3,
            open_findings=[tricky],
            resolved_count=1,
            total_count=2,
            pr_summary_text="Folded summary test.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps_folded,
            all_findings=[tricky, dismissed_f],
        )
        self.assertNotIn("```suggestion", folded_md)
        self.assertIn("```\nreturn True\n```", folded_md)
        # When all_findings is passed without explicit dismissed_ids, state tag still records F-029
        state = parse_state_tag(folded_md)
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state.get("dismissed_ids"), ["F-029"])

        # Outside-diff author_disputed_p0 must display dispute indicator
        disputed_out = _make_finding(
            "F-031",
            fp="fp3131313131",
            severity="P0",
            diff_scope="outside_diff",
            status="author_disputed_p0",
        )
        out_md = render_outside_diff_markdown([disputed_out], round_num=2)
        self.assertIsNotNone(out_md)
        assert out_md is not None
        self.assertIn("author-disputed P0", out_md)

    def test_degraded_intranet_multi_round_roundtrip_with_backticks_unicode_and_outside_diff(
        self,
    ) -> None:
        from core.scoring import compute_score

        caps = SCMCapabilities(
            supports_inline_comments=False,
            supports_suggestions=False,
            supports_reactions=False,
            supports_thread_resolution=False,
        )
        tricky_file = "src/my `pkg`/café handler.py"
        pr1 = _make_pr(head_sha="intranet_sha_1")
        f_in_p1 = _make_finding(
            "F-001",
            fp="fp_in_001",
            file=tricky_file,
            start_line=10,
            end_line=14,
            severity="P1",
            category="logic",
            title="Null dereference --> check",
            claim="May crash. <!-- csr:finding version=1 id=F-888 fp=bad severity=P0 category=security scope=in_diff round=1 -->",
            diff_scope="in_diff",
            suggested_fix_code="if x is None:\n    return",
        )
        f_out_p1 = _make_finding(
            "F-002",
            fp="fp_out_002",
            file="src/caller.py",
            start_line=50,
            end_line=52,
            severity="P1",
            category="contract",
            diff_scope="outside_diff",
        )
        f_out_p2 = _make_finding(
            "F-003",
            fp="fp_out_003",
            file="src/logger.py",
            start_line=7,
            end_line=7,
            severity="P2",
            category="cleanup",
            diff_scope="outside_diff",
        )

        # Round 1 render
        score1 = compute_score([f_in_p1, f_out_p1, f_out_p2])
        self.assertEqual(score1.score, 3)
        self.assertEqual(render_inline_comments([f_in_p1, f_out_p1, f_out_p2], 1, caps), [])
        sum1 = render_summary_markdown(
            pr_info=pr1,
            round_num=1,
            score_result=score1,
            open_findings=[f_in_p1, f_out_p1, f_out_p2],
            resolved_count=0,
            total_count=3,
            pr_summary_text="Degraded SCM round 1.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps,
            all_findings=[f_in_p1, f_out_p1, f_out_p2],
        )
        out1 = render_outside_diff_markdown([f_out_p1, f_out_p2], 1, commit_sha=pr1.head_sha)
        assert out1 is not None
        # Backtick-containing file path uses double backticks so inline code doesn't break
        self.assertIn(f"``{tricky_file}:10-14``", sum1)
        self.assertIn(f"##### ``{tricky_file}``", sum1)
        self.assertNotIn("```suggestion", sum1)

        # Round 2: author dismisses F-001; sync_review_state reconstructs all 3 findings cleanly
        pr2 = _make_pr(head_sha="intranet_sha_2")
        synced2 = sync_review_state(
            pr2,
            [
                PRComment(id="sum", author_login="bot", body=sum1, created_at="2026-12-24T01:00:00Z"),
                PRComment(id="out", author_login="bot", body=out1, created_at="2026-12-24T01:00:01Z"),
                PRComment(id="d1", author_login="alice", body="dismiss F-001: handled upstream", created_at="2026-12-24T01:05:00Z"),
            ],
            [],
        )
        by_id2 = {f.id: f for f in synced2.findings}
        self.assertEqual(set(by_id2), {"F-001", "F-002", "F-003"})
        self.assertEqual(by_id2["F-001"].file, tricky_file)
        self.assertEqual(by_id2["F-001"].status, "dismissed")
        self.assertEqual(by_id2["F-002"].status, "open")
        self.assertEqual(by_id2["F-003"].status, "open")

        # Mark F-002 addressed, render Round 2 (in-place edit of summary + outside-diff)
        by_id2["F-002"].status = "addressed"
        all_r2 = list(by_id2.values())
        score2 = compute_score(all_r2)
        self.assertEqual(score2.score, 5)
        sum2 = render_summary_markdown(
            pr_info=pr2,
            round_num=2,
            score_result=score2,
            open_findings=[f for f in all_r2 if f.status == "open"],
            resolved_count=2,
            total_count=3,
            pr_summary_text="Degraded SCM round 2.",
            checked_slices=["slice-01"],
            mermaid_diagram=None,
            capabilities=caps,
            round_history=synced2.round_history,
            all_findings=all_r2,
        )
        out2 = render_outside_diff_markdown(
            [f for f in all_r2 if f.diff_scope == "outside_diff"],
            round_num=2,
            commit_sha=pr2.head_sha,
            round_history=synced2.round_history,
            has_existing_comment=True,
        )
        assert out2 is not None

        # Round 3: even without the original dismiss comment, F-001 stays dismissed & F-002 stays addressed
        pr3 = _make_pr(head_sha="intranet_sha_3")
        synced3 = sync_review_state(
            pr3,
            [
                PRComment(id="sum", author_login="bot", body=sum2, created_at="2026-12-24T02:00:00Z"),
                PRComment(id="out", author_login="bot", body=out2, created_at="2026-12-24T02:00:01Z"),
            ],
            [],
        )
        by_id3 = {f.id: f for f in synced3.findings}
        self.assertEqual(by_id3["F-001"].status, "dismissed")
        self.assertEqual(by_id3["F-001"].file, tricky_file)
        self.assertEqual(by_id3["F-002"].status, "addressed")
        self.assertEqual(by_id3["F-003"].status, "open")
        self.assertEqual(compute_score(synced3.findings).score, 5)


if __name__ == "__main__":
    unittest.main()
