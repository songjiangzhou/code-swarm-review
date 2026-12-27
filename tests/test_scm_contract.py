"""Reusable SCMAdapter contract test suite, InMemorySCMAdapter, and plugin loader tests."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from core.config import SCMConfig
from core.models import InlineComment, PRComment, PRInfo, Reaction, ReviewThread, SCMCapabilities
from core.scm import load_adapter, register_provider
from core.scm.base import SCMAdapter, SCMError


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class InMemorySCMAdapter(SCMAdapter):
    """In-memory SCMAdapter for contract tests, plugin-loader tests, and integration tests."""

    def __init__(
        self,
        repo_root: str = ".",
        options: dict[str, Any] | None = None,
        *,
        capabilities: SCMCapabilities | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.options = dict(options or {})
        self._capabilities = capabilities or self.options.get("capabilities") or SCMCapabilities()
        self._prs: dict[str, PRInfo] = {}
        self._full_diffs: dict[str, str] = {}
        self._range_diffs: dict[tuple[str, str, str], str] = {}
        self._pr_comments: dict[str, list[PRComment]] = {}
        self._review_threads: dict[str, list[ReviewThread]] = {}
        self._next_comment_seq = 1
        self._next_thread_seq = 1
        self.fetched_heads: list[tuple[str, str]] = []
        self.approvals: list[tuple[str, str, str]] = []

    def capabilities(self) -> SCMCapabilities:
        return self._capabilities

    def seed_pr(
        self,
        pr: PRInfo,
        *,
        full_diff: str = "",
        range_diffs: dict[tuple[str, str], str] | None = None,
        comments: list[PRComment] | None = None,
        threads: list[ReviewThread] | None = None,
    ) -> None:
        self._prs[pr.id] = pr
        self._full_diffs[pr.id] = full_diff
        for (base_sha, head_sha), diff_text in (range_diffs or {}).items():
            self._range_diffs[(pr.id, base_sha, head_sha)] = diff_text
        self._pr_comments.setdefault(pr.id, [])
        if comments:
            self._pr_comments[pr.id].extend(comments)
        self._review_threads.setdefault(pr.id, [])
        if threads:
            self._review_threads[pr.id].extend(threads)

    def _require_pr(self, pr_ref: str) -> PRInfo:
        if pr_ref in self._prs:
            return self._prs[pr_ref]
        for pr in self._prs.values():
            if str(pr.number) == pr_ref:
                return pr
        raise SCMError(f"PR not found: {pr_ref!r}")

    def get_pr(self, pr_ref: str) -> PRInfo:
        return self._require_pr(pr_ref)

    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
        pr = self._require_pr(pr_ref)
        self.fetched_heads.append((pr_ref, repo_root))
        return pr.head_sha

    def get_pr_diff(
        self, pr_ref: str, base_sha: str | None = None, head_sha: str | None = None
    ) -> str:
        pr = self._require_pr(pr_ref)
        if base_sha is not None and head_sha is not None:
            key = (pr.id, base_sha, head_sha)
            if key not in self._range_diffs:
                raise SCMError(f"Range diff not found for {pr_ref}: {base_sha}..{head_sha}")
            return self._range_diffs[key]
        if base_sha is not None or head_sha is not None:
            raise SCMError("Both base_sha and head_sha must be provided together")
        return self._full_diffs.get(pr.id, "")

    def list_pr_comments(self, pr_ref: str) -> list[PRComment]:
        pr = self._require_pr(pr_ref)
        return list(self._pr_comments.get(pr.id, []))

    def list_review_threads(self, pr_ref: str) -> list[ReviewThread]:
        pr = self._require_pr(pr_ref)
        return list(self._review_threads.get(pr.id, []))

    def post_pr_comment(
        self, pr_ref: str, body: str, existing_comment_id: str | None = None
    ) -> str:
        pr = self._require_pr(pr_ref)
        comments = self._pr_comments.setdefault(pr.id, [])
        if existing_comment_id and self._capabilities.supports_comment_edit:
            for comment in comments:
                if comment.id == existing_comment_id:
                    comment.body = body
                    return existing_comment_id
            raise SCMError(f"Comment not found for update: {existing_comment_id!r}")

        comment_id = f"c-{self._next_comment_seq}"
        self._next_comment_seq += 1
        comments.append(
            PRComment(
                id=comment_id,
                author_login="csr-bot",
                body=body,
                created_at="2026-12-24T12:00:00Z",
            )
        )
        return comment_id

    def post_inline_comments(
        self, pr_ref: str, commit_sha: str, comments: list[InlineComment]
    ) -> list[str]:
        pr = self._require_pr(pr_ref)
        if not comments:
            return []

        if not self._capabilities.supports_inline_comments:
            grouped_sections = [
                f"### `{item.path}:{item.line}`\n{item.body}" for item in comments
            ]
            grouped_body = "\n\n".join(grouped_sections)
            return [self.post_pr_comment(pr_ref, grouped_body)]

        threads = self._review_threads.setdefault(pr.id, [])
        created_ids: list[str] = []
        for item in comments:
            thread_id = f"t-{self._next_thread_seq}"
            comment_id = f"rc-{self._next_comment_seq}"
            self._next_thread_seq += 1
            self._next_comment_seq += 1
            threads.append(
                ReviewThread(
                    id=thread_id,
                    path=item.path,
                    line=item.line,
                    start_line=item.start_line,
                    is_resolved=False,
                    is_outdated=False,
                    comments=[
                        PRComment(
                            id=comment_id,
                            author_login="csr-bot",
                            body=item.body,
                            created_at="2026-12-24T12:00:00Z",
                        )
                    ],
                )
            )
            created_ids.append(thread_id)
        return created_ids

    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
        self._require_pr(pr_ref)
        if not self._capabilities.supports_approve:
            raise SCMError("approve_pr is not supported by this adapter")
        self.approvals.append((pr_ref, commit_sha, body))

    def list_merged_prs(
        self, target_branch: str, since_iso: str, until_iso: str
    ) -> list[PRInfo]:
        since_dt = _parse_iso(since_iso)
        until_dt = _parse_iso(until_iso)
        matched: list[PRInfo] = []
        for pr in self._prs.values():
            if pr.state.upper() != "MERGED":
                continue
            if pr.base_branch != target_branch:
                continue
            if not pr.merged_at:
                continue
            merged_dt = _parse_iso(pr.merged_at)
            if since_dt <= merged_dt <= until_dt:
                matched.append(pr)
        return matched

    @staticmethod
    def _normalize_reaction(reaction: str) -> str:
        token = reaction.strip().lower()
        if token in ("+1", "thumbs_up", "up", "👍"):
            return "+1"
        if token in ("-1", "thumbs_down", "down", "👎"):
            return "-1"
        raise ValueError(f"Unsupported reaction: {reaction!r}")

    def add_comment_reaction(
        self,
        pr_ref: str,
        comment_id: str,
        reaction: str,
        *,
        is_review_comment: bool = True,
    ) -> None:
        pr = self._require_pr(pr_ref)
        if not self._capabilities.supports_reactions:
            raise SCMError("add_comment_reaction is not supported by this adapter")
        normalized = self._normalize_reaction(reaction)
        target_comment: PRComment | None = None
        if is_review_comment:
            for thread in self._review_threads.get(pr.id, []):
                for comment in thread.comments:
                    if comment.id == comment_id:
                        target_comment = comment
                        break
                if target_comment is not None:
                    break
        else:
            for comment in self._pr_comments.get(pr.id, []):
                if comment.id == comment_id:
                    target_comment = comment
                    break
        if target_comment is None:
            raise SCMError(f"Comment not found for reaction: {comment_id!r}")
        target_comment.reactions.append(Reaction(content=normalized, user_login="csr-actor"))

    def reply_review_thread(self, pr_ref: str, thread_id: str, body: str) -> str:
        pr = self._require_pr(pr_ref)
        if not body.strip():
            raise ValueError("Reply body must be non-empty")
        for thread in self._review_threads.get(pr.id, []):
            if thread.id == thread_id:
                comment_id = f"rc-{self._next_comment_seq}"
                self._next_comment_seq += 1
                thread.comments.append(
                    PRComment(
                        id=comment_id,
                        author_login="csr-actor",
                        body=body,
                        created_at="2026-12-27T12:00:00Z",
                    )
                )
                return comment_id
        raise SCMError(f"Review thread not found: {thread_id!r}")

    def resolve_review_thread(self, pr_ref: str, thread_id: str) -> None:
        pr = self._require_pr(pr_ref)
        if not self._capabilities.supports_thread_resolution:
            raise SCMError("resolve_review_thread is not supported by this adapter")
        for thread in self._review_threads.get(pr.id, []):
            if thread.id == thread_id:
                thread.is_resolved = True
                return
        raise SCMError(f"Review thread not found: {thread_id!r}")


class SCMAdapterContractMixin:
    """Reusable contract assertions for any SCMAdapter implementation.

    Subclasses should define ``self.adapter``, ``self.pr_ref``, ``self.repo_root``,
    ``self.range_base_sha``, ``self.range_head_sha``, ``self.target_branch``,
    ``self.since_iso``, ``self.until_iso``, and ``self.expected_merged_pr_ids``
    in ``setUp``.
    """

    adapter: SCMAdapter
    pr_ref: str
    repo_root: str
    range_base_sha: str
    range_head_sha: str
    target_branch: str
    since_iso: str
    until_iso: str
    expected_merged_pr_ids: set[str]

    def create_adapter_with_capabilities(
        self, capabilities: SCMCapabilities
    ) -> SCMAdapter | None:
        """Override in subclasses that support instantiating capability variants."""
        return None

    def test_contract_get_pr_and_diff(self) -> None:
        pr = self.adapter.get_pr(self.pr_ref)
        self.assertIsInstance(pr, PRInfo)
        self.assertTrue(pr.id)
        self.assertGreater(pr.number, 0)
        self.assertTrue(pr.base_sha)
        self.assertTrue(pr.head_sha)
        self.assertTrue(pr.author_login)

        fetched_sha = self.adapter.fetch_pr_head(self.pr_ref, self.repo_root)
        self.assertEqual(fetched_sha, pr.head_sha)

        full_diff = self.adapter.get_pr_diff(self.pr_ref)
        self.assertIn("diff --git", full_diff)

        range_diff = self.adapter.get_pr_diff(
            self.pr_ref,
            base_sha=self.range_base_sha,
            head_sha=self.range_head_sha,
        )
        self.assertIn("diff --git", range_diff)

    def test_contract_pr_comment_fingerprint_roundtrip_and_edit(self) -> None:
        marker_v1 = "<!-- csr:state version=1 round=1 commit=aaa111 score=3/5 open=F-001 -->"
        cid1 = self.adapter.post_pr_comment(
            self.pr_ref,
            f"Summary v1\n{marker_v1}",
        )
        self.assertTrue(cid1)
        comments_after_create = self.adapter.list_pr_comments(self.pr_ref)
        self.assertTrue(any(c.id == cid1 and marker_v1 in c.body for c in comments_after_create))

        marker_v2 = "<!-- csr:state version=1 round=2 commit=bbb222 score=5/5 open= -->"
        cid2 = self.adapter.post_pr_comment(
            self.pr_ref,
            f"Summary v2\n{marker_v2}",
            existing_comment_id=cid1,
        )
        comments_after_edit = self.adapter.list_pr_comments(self.pr_ref)
        if self.adapter.capabilities().supports_comment_edit:
            self.assertEqual(cid2, cid1)
            matching = [c for c in comments_after_edit if c.id == cid1]
            self.assertEqual(len(matching), 1)
            self.assertIn(marker_v2, matching[0].body)
        else:
            self.assertNotEqual(cid2, cid1)
            self.assertTrue(any(c.id == cid2 and marker_v2 in c.body for c in comments_after_edit))

    def test_contract_inline_comment_fingerprint_roundtrip(self) -> None:
        pr = self.adapter.get_pr(self.pr_ref)
        fp_tag = (
            "<!-- csr:finding version=1 id=F-001 fp=deadbeef1234 "
            "severity=P1 category=correctness scope=in_diff round=1 -->"
        )
        inline = InlineComment(
            path="src/app.py",
            line=12,
            start_line=10,
            body=f"**[P1 High]** Missing null guard\n{fp_tag}",
        )
        posted_ids = self.adapter.post_inline_comments(self.pr_ref, pr.head_sha, [inline])
        self.assertGreaterEqual(len(posted_ids), 1)

        if self.adapter.capabilities().supports_inline_comments:
            threads = self.adapter.list_review_threads(self.pr_ref)
            self.assertTrue(
                any(
                    t.path == "src/app.py"
                    and t.line == 12
                    and any(fp_tag in c.body for c in t.comments)
                    for t in threads
                )
            )
        else:
            comments = self.adapter.list_pr_comments(self.pr_ref)
            self.assertTrue(any(fp_tag in c.body for c in comments))

    def test_contract_list_merged_prs_filters_branch_and_date_window(self) -> None:
        merged = self.adapter.list_merged_prs(
            self.target_branch, self.since_iso, self.until_iso
        )
        self.assertEqual({pr.id for pr in merged}, self.expected_merged_pr_ids)
        for pr in merged:
            self.assertEqual(pr.base_branch, self.target_branch)
            self.assertEqual(pr.state.upper(), "MERGED")

    def test_contract_approve_and_capability_degradation(self) -> None:
        caps = self.adapter.capabilities()
        self.assertIsInstance(caps, SCMCapabilities)
        pr = self.adapter.get_pr(self.pr_ref)

        if caps.supports_approve:
            self.adapter.approve_pr(self.pr_ref, pr.head_sha, "5/5 Production ready")
        else:
            with self.assertRaises(SCMError):
                self.adapter.approve_pr(self.pr_ref, pr.head_sha, "5/5 Production ready")

        no_edit = self.create_adapter_with_capabilities(
            SCMCapabilities(supports_comment_edit=False)
        )
        if no_edit is not None:
            c1 = no_edit.post_pr_comment(self.pr_ref, "Round 1\n<!-- csr:state round=1 -->")
            c2 = no_edit.post_pr_comment(
                self.pr_ref,
                "Round 2\n<!-- csr:state round=2 -->",
                existing_comment_id=c1,
            )
            self.assertNotEqual(c1, c2)
            self.assertEqual(len(no_edit.list_pr_comments(self.pr_ref)), 2)

        no_inline = self.create_adapter_with_capabilities(
            SCMCapabilities(supports_inline_comments=False, supports_suggestions=False)
        )
        if no_inline is not None:
            tag = "<!-- csr:finding version=1 id=F-099 fp=cafe0000beef severity=P2 -->"
            ids = no_inline.post_inline_comments(
                self.pr_ref,
                pr.head_sha,
                [InlineComment(path="src/lib.py", line=7, body=f"Issue\n{tag}")],
            )
            self.assertEqual(len(ids), 1)
            comments = no_inline.list_pr_comments(self.pr_ref)
            self.assertTrue(any(tag in c.body for c in comments))

        no_approve = self.create_adapter_with_capabilities(
            SCMCapabilities(supports_approve=False)
        )
        if no_approve is not None:
            self.assertFalse(no_approve.capabilities().supports_approve)
            with self.assertRaises(SCMError):
                no_approve.approve_pr(self.pr_ref, pr.head_sha, "LGTM")

    def test_contract_reactions_reply_and_thread_resolution(self) -> None:
        caps = self.adapter.capabilities()
        pr = self.adapter.get_pr(self.pr_ref)

        if caps.supports_inline_comments:
            threads = self.adapter.list_review_threads(self.pr_ref)
            if not threads:
                self.adapter.post_inline_comments(
                    self.pr_ref,
                    pr.head_sha,
                    [InlineComment(path="src/app.py", line=12, body="Contract thread seed")],
                )
                threads = self.adapter.list_review_threads(self.pr_ref)
            self.assertGreaterEqual(len(threads), 1)
            target_thread = threads[0]
            self.assertGreaterEqual(len(target_thread.comments), 1)
            root_comment = target_thread.comments[0]

            if caps.supports_reactions:
                self.adapter.add_comment_reaction(
                    self.pr_ref, root_comment.id, "+1", is_review_comment=True
                )
                self.adapter.add_comment_reaction(
                    self.pr_ref, root_comment.id, "-1", is_review_comment=True
                )
                refreshed = self.adapter.list_review_threads(self.pr_ref)
                updated_root = next(
                    c
                    for t in refreshed
                    if t.id == target_thread.id
                    for c in t.comments
                    if c.id == root_comment.id
                )
                rx_contents = {r.content.strip().lower() for r in updated_root.reactions}
                self.assertTrue(rx_contents & {"+1", "thumbs_up"})
                self.assertTrue(rx_contents & {"-1", "thumbs_down"})
            else:
                with self.assertRaises(SCMError):
                    self.adapter.add_comment_reaction(
                        self.pr_ref, root_comment.id, "+1", is_review_comment=True
                    )

            reply_id = self.adapter.reply_review_thread(
                self.pr_ref, target_thread.id, "Fixed in local commit"
            )
            self.assertTrue(reply_id)
            refreshed_after_reply = self.adapter.list_review_threads(self.pr_ref)
            replied_thread = next(t for t in refreshed_after_reply if t.id == target_thread.id)
            self.assertTrue(
                any(
                    c.id == reply_id and "Fixed in local commit" in c.body
                    for c in replied_thread.comments
                )
            )

            if caps.supports_thread_resolution:
                self.adapter.resolve_review_thread(self.pr_ref, target_thread.id)
                refreshed_after_resolve = self.adapter.list_review_threads(self.pr_ref)
                resolved_thread = next(
                    t for t in refreshed_after_resolve if t.id == target_thread.id
                )
                self.assertTrue(resolved_thread.is_resolved)
            else:
                with self.assertRaises(SCMError):
                    self.adapter.resolve_review_thread(self.pr_ref, target_thread.id)
        else:
            comment_id = self.adapter.post_pr_comment(self.pr_ref, "Contract top-level comment")
            if caps.supports_reactions:
                self.adapter.add_comment_reaction(
                    self.pr_ref, comment_id, "+1", is_review_comment=False
                )
                self.adapter.add_comment_reaction(
                    self.pr_ref, comment_id, "-1", is_review_comment=False
                )
                comments = self.adapter.list_pr_comments(self.pr_ref)
                updated_comment = next(c for c in comments if c.id == comment_id)
                rx_contents = {r.content.strip().lower() for r in updated_comment.reactions}
                self.assertTrue(rx_contents & {"+1", "thumbs_up"})
                self.assertTrue(rx_contents & {"-1", "thumbs_down"})
            else:
                with self.assertRaises(SCMError):
                    self.adapter.add_comment_reaction(
                        self.pr_ref, comment_id, "+1", is_review_comment=False
                    )

        no_reactions = self.create_adapter_with_capabilities(
            SCMCapabilities(supports_reactions=False)
        )
        if no_reactions is not None:
            no_rx_threads = no_reactions.list_review_threads(self.pr_ref)
            if no_rx_threads:
                with self.assertRaises(SCMError):
                    no_reactions.add_comment_reaction(
                        self.pr_ref, no_rx_threads[0].comments[0].id, "+1", is_review_comment=True
                    )
            else:
                cid = no_reactions.post_pr_comment(self.pr_ref, "No reactions seed")
                with self.assertRaises(SCMError):
                    no_reactions.add_comment_reaction(
                        self.pr_ref, cid, "+1", is_review_comment=False
                    )

        no_resolve = self.create_adapter_with_capabilities(
            SCMCapabilities(supports_thread_resolution=False)
        )
        if no_resolve is not None:
            no_res_threads = no_resolve.list_review_threads(self.pr_ref)
            if no_res_threads:
                with self.assertRaises(SCMError):
                    no_resolve.resolve_review_thread(self.pr_ref, no_res_threads[0].id)


def _seed_contract_adapter(capabilities: SCMCapabilities | None = None) -> InMemorySCMAdapter:
    adapter = InMemorySCMAdapter(repo_root=".", capabilities=capabilities)
    open_pr = PRInfo(
        id="42",
        number=42,
        title="Add auth guard",
        body="Fixes auth check",
        url="https://git.example/org/repo/pull/42",
        state="OPEN",
        is_draft=False,
        author_login="alice",
        base_branch="main",
        head_branch="feat/auth",
        base_sha="1111111111111111111111111111111111111111",
        head_sha="2222222222222222222222222222222222222222",
    )
    adapter.seed_pr(
        open_pr,
        full_diff="diff --git a/src/app.py b/src/app.py\n+if user is None:\n+    return None\n",
        range_diffs={
            (
                "1111111111111111111111111111111111111111",
                "2222222222222222222222222222222222222222",
            ): "diff --git a/src/app.py b/src/app.py\n+return None\n"
        },
        threads=[
            ReviewThread(
                id="t-seed",
                path="src/old.py",
                line=3,
                comments=[
                    PRComment(
                        id="c-seed",
                        author_login="bob",
                        body="Prior note",
                        reactions=[Reaction(content="THUMBS_UP", user_login="alice")],
                    )
                ],
            )
        ],
    )
    adapter.seed_pr(
        PRInfo(
            id="40",
            number=40,
            title="Merged in window",
            body="",
            url="https://git.example/org/repo/pull/40",
            state="MERGED",
            is_draft=False,
            author_login="bob",
            base_branch="main",
            head_branch="fix/a",
            base_sha="aaaa",
            head_sha="bbbb",
            merge_commit_sha="cccc",
            merged_at="2026-12-24T10:30:00Z",
        )
    )
    adapter.seed_pr(
        PRInfo(
            id="41",
            number=41,
            title="Merged on release branch",
            body="",
            url="https://git.example/org/repo/pull/41",
            state="MERGED",
            is_draft=False,
            author_login="bob",
            base_branch="release",
            head_branch="fix/b",
            base_sha="dddd",
            head_sha="eeee",
            merge_commit_sha="ffff",
            merged_at="2026-12-24T11:00:00Z",
        )
    )
    adapter.seed_pr(
        PRInfo(
            id="39",
            number=39,
            title="Merged yesterday",
            body="",
            url="https://git.example/org/repo/pull/39",
            state="MERGED",
            is_draft=False,
            author_login="carol",
            base_branch="main",
            head_branch="fix/c",
            base_sha="1234",
            head_sha="5678",
            merge_commit_sha="9abc",
            merged_at="2026-12-23T23:59:59Z",
        )
    )
    return adapter


class TestInMemorySCMAdapterContract(SCMAdapterContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = "."
        self.pr_ref = "42"
        self.range_base_sha = "1111111111111111111111111111111111111111"
        self.range_head_sha = "2222222222222222222222222222222222222222"
        self.target_branch = "main"
        self.since_iso = "2026-12-24T00:00:00Z"
        self.until_iso = "2026-12-24T23:59:59Z"
        self.expected_merged_pr_ids = {"40"}
        self.adapter = _seed_contract_adapter()

    def create_adapter_with_capabilities(
        self, capabilities: SCMCapabilities
    ) -> SCMAdapter | None:
        return _seed_contract_adapter(capabilities=capabilities)


class _EnumReactionNoSeedInMemoryAdapter(InMemorySCMAdapter):
    """Contract test adapter returning THUMBS_UP/THUMBS_DOWN without pre-seeded threads."""

    def add_comment_reaction(
        self,
        pr_ref: str,
        comment_id: str,
        reaction: str,
        *,
        is_review_comment: bool = True,
    ) -> None:
        mapped = "THUMBS_UP" if reaction == "+1" else ("THUMBS_DOWN" if reaction == "-1" else reaction)
        super().add_comment_reaction(
            pr_ref, comment_id, mapped, is_review_comment=is_review_comment
        )


def _seed_no_threads_adapter(
    capabilities: SCMCapabilities | None = None,
) -> _EnumReactionNoSeedInMemoryAdapter:
    base = _seed_contract_adapter(capabilities=capabilities)
    adapter = _EnumReactionNoSeedInMemoryAdapter(repo_root=".", capabilities=capabilities)
    adapter._prs = base._prs
    adapter._full_diffs = base._full_diffs
    adapter._range_diffs = base._range_diffs
    adapter._pr_comments = base._pr_comments
    adapter._review_threads = {k: [] for k in base._review_threads}
    return adapter


class TestNoInlineAndEnumReactionContract(SCMAdapterContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = "."
        self.pr_ref = "42"
        self.range_base_sha = "1111111111111111111111111111111111111111"
        self.range_head_sha = "2222222222222222222222222222222222222222"
        self.target_branch = "main"
        self.since_iso = "2026-12-24T00:00:00Z"
        self.until_iso = "2026-12-24T23:59:59Z"
        self.expected_merged_pr_ids = {"40"}
        self.adapter = _seed_no_threads_adapter(
            SCMCapabilities(supports_inline_comments=False, supports_thread_resolution=False)
        )


class TestInlineNoPreseedEnumReactionContract(SCMAdapterContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = "."
        self.pr_ref = "42"
        self.range_base_sha = "1111111111111111111111111111111111111111"
        self.range_head_sha = "2222222222222222222222222222222222222222"
        self.target_branch = "main"
        self.since_iso = "2026-12-24T00:00:00Z"
        self.until_iso = "2026-12-24T23:59:59Z"
        self.expected_merged_pr_ids = {"40"}
        self.adapter = _seed_no_threads_adapter(SCMCapabilities())


class _NotAnAdapter:
    def __init__(self, repo_root: str = ".", options: dict[str, Any] | None = None) -> None:
        self.repo_root = repo_root
        self.options = options


class TestPluginLoader(unittest.TestCase):
    def test_load_external_plugin_module_via_colon_spec(self) -> None:
        from tests.test_scm_contract import InMemorySCMAdapter as LoadedInMemorySCMAdapter

        cfg = SCMConfig(
            provider="intranet",
            plugin_module="tests.test_scm_contract:InMemorySCMAdapter",
            options={"base_url": "https://git.internal"},
        )
        adapter = load_adapter(cfg, repo_root="/tmp/repo")
        self.assertIsInstance(adapter, SCMAdapter)
        self.assertIsInstance(adapter, LoadedInMemorySCMAdapter)
        self.assertEqual(adapter.repo_root, "/tmp/repo")
        self.assertEqual(adapter.options, {"base_url": "https://git.internal"})

    def test_unknown_provider_raises_value_error(self) -> None:
        cfg = SCMConfig(provider="unknown-git-host", plugin_module=None, options={})
        with self.assertRaises(ValueError):
            load_adapter(cfg, repo_root="/tmp/repo")

    def test_register_custom_provider(self) -> None:
        from core.scm import _PROVIDER_REGISTRY

        self.addCleanup(_PROVIDER_REGISTRY.pop, "custom-mem", None)
        register_provider("custom-mem", InMemorySCMAdapter)
        cfg = SCMConfig(provider="custom-mem", plugin_module=None, options={"token": "x"})
        adapter = load_adapter(cfg, repo_root="/tmp/repo")
        self.assertIsInstance(adapter, InMemorySCMAdapter)
        self.assertEqual(adapter.options, {"token": "x"})

    def test_intranet_template_loads_and_stubs_raise_not_implemented(self) -> None:
        cfg = SCMConfig(
            provider="intranet",
            plugin_module="core.scm.intranet_template:IntranetSCMAdapter",
            options={"base_url": "https://git.internal.example"},
        )
        adapter = load_adapter(cfg, repo_root="/tmp/repo")
        caps = adapter.capabilities()
        self.assertFalse(caps.supports_reactions)
        with self.assertRaises(NotImplementedError):
            adapter.get_pr("42")
        with self.assertRaises(NotImplementedError):
            adapter.add_comment_reaction("42", "c-1", "+1")
        with self.assertRaises(NotImplementedError):
            adapter.reply_review_thread("42", "t-1", "fixed")
        with self.assertRaises(NotImplementedError):
            adapter.resolve_review_thread("42", "t-1")

    def test_legacy_nine_method_adapter_defaults_raise_scm_error(self) -> None:
        class _LegacyAdapter(SCMAdapter):
            def capabilities(self) -> SCMCapabilities:
                return SCMCapabilities()

            def get_pr(self, pr_ref: str) -> PRInfo:
                raise NotImplementedError

            def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
                raise NotImplementedError

            def get_pr_diff(
                self, pr_ref: str, base_sha: str | None = None, head_sha: str | None = None
            ) -> str:
                raise NotImplementedError

            def list_pr_comments(self, pr_ref: str) -> list[PRComment]:
                return []

            def list_review_threads(self, pr_ref: str) -> list[ReviewThread]:
                return []

            def post_pr_comment(
                self, pr_ref: str, body: str, existing_comment_id: str | None = None
            ) -> str:
                return "1"

            def post_inline_comments(
                self, pr_ref: str, commit_sha: str, comments: list[InlineComment]
            ) -> list[str]:
                return []

            def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
                return None

            def list_merged_prs(
                self, target_branch: str, since_iso: str, until_iso: str
            ) -> list[PRInfo]:
                return []

        legacy = _LegacyAdapter()
        with self.assertRaises(SCMError):
            legacy.add_comment_reaction("42", "c-1", "+1")
        with self.assertRaises(SCMError):
            legacy.reply_review_thread("42", "t-1", "fixed")
        with self.assertRaises(SCMError):
            legacy.resolve_review_thread("42", "t-1")
        self.assertFalse(legacy.fetch_commit("/tmp/repo", "a" * 40))

    def test_default_fetch_commit_returns_false(self) -> None:
        adapter = InMemorySCMAdapter()
        self.assertFalse(adapter.fetch_commit("/tmp/repo", "a" * 40))

    def test_invalid_plugin_spec_and_non_adapter_rejected(self) -> None:
        from core.scm import _PROVIDER_REGISTRY

        self.addCleanup(_PROVIDER_REGISTRY.pop, "bad", None)
        bad_spec = SCMConfig(provider="x", plugin_module="tests.test_scm_contract", options={})
        with self.assertRaises(ValueError):
            load_adapter(bad_spec, repo_root=".")

        not_adapter = SCMConfig(
            provider="x",
            plugin_module="tests.test_scm_contract:_NotAnAdapter",
            options={},
        )
        with self.assertRaises(TypeError):
            load_adapter(not_adapter, repo_root=".")

        with self.assertRaises(TypeError):
            register_provider("bad", _NotAnAdapter)  # type: ignore[arg-type]
        self.assertNotIn("bad", _PROVIDER_REGISTRY)

    def test_relative_and_malformed_plugin_module_specs_raise_value_error(self) -> None:
        from core.scm import _PROVIDER_REGISTRY

        self.addCleanup(_PROVIDER_REGISTRY.pop, "bad-rel", None)
        for bad_spec in [
            ".relative:InMemorySCMAdapter",
            "..parent.mod:InMemorySCMAdapter",
            "pkg..mod:InMemorySCMAdapter",
            "pkg.mod.:InMemorySCMAdapter",
            "pkg mod:InMemorySCMAdapter",
            "tests.test_scm_contract:Not.An.Ident",
            "tests.test_scm_contract:123Invalid",
        ]:
            with self.subTest(bad_spec=bad_spec):
                cfg = SCMConfig(provider="x", plugin_module=bad_spec, options={})
                with self.assertRaises(ValueError):
                    load_adapter(cfg, repo_root=".")
                with self.assertRaises(ValueError):
                    register_provider("bad-rel", bad_spec)
        self.assertNotIn("bad-rel", _PROVIDER_REGISTRY)


if __name__ == "__main__":
    unittest.main()
