"""Copy-and-implement skeleton for intranet Git-hosting SCMAdapter plugins.

Usage modes:
1. In-repo integration: copy this file to ``core/scm/<company>.py``, implement all
   abstract methods, and call ``register_provider("<company>", "<module>:<Class>")``
   or configure ``scm.plugin_module`` in ``.csr/config.json``.
2. Zero-fork plugin: copy this file into an internal Python package on ``PYTHONPATH``
   and set ``"scm": {"provider": "intranet", "plugin_module": "internal_pkg:IntranetAdapter"}``
   in the target repository's ``.csr/config.json``.
"""

from __future__ import annotations

from typing import Any

from core.models import InlineComment, PRComment, PRInfo, ReviewThread, SCMCapabilities
from core.scm.base import SCMAdapter, SCMError

__all__ = ["IntranetSCMAdapter", "SCMAdapter", "SCMError"]


class IntranetSCMAdapter(SCMAdapter):
    """Template SCMAdapter for an internal Git platform (e.g., without reactions).

    Adjust ``_CAPABILITIES`` to match the exact features exposed by your intranet
    platform API. Core rendering, scoring, and feedback-sync logic automatically
    degrade behavior when capability flags are ``False``.
    """

    _CAPABILITIES = SCMCapabilities(
        supports_inline_comments=True,
        supports_suggestions=False,
        supports_reactions=False,
        supports_thread_resolution=True,
        supports_comment_edit=True,
        supports_approve=True,
    )

    def __init__(self, repo_root: str, options: dict[str, Any] | None = None) -> None:
        self.repo_root = repo_root
        self.options = dict(options or {})
        # Example: read host URL or auth token env var name from self.options
        # self.base_url = self.options.get("base_url", "https://git.internal.example")

    def capabilities(self) -> SCMCapabilities:
        """Return the platform's capability flags.

        Degradation behavior when flags are False:
        - ``supports_inline_comments=False``: inline findings are folded into a
          grouped top-level comment while preserving ``<!-- csr:finding ... -->``.
        - ``supports_suggestions=False``: suggestion blocks render as standard
          fenced code blocks instead of platform-native suggestion widgets.
        - ``supports_reactions=False``: Skill 2 relies on ``dismiss <ID>: ...``
          replies and commit-diff adoption checks instead of +/-1 reactions.
        - ``supports_thread_resolution=False``: convergence relies on replies,
          commit diffs, and ``<!-- csr:state ... -->`` markers.
        - ``supports_comment_edit=False``: ``post_pr_comment`` posts a new
          comment each round rather than mutating ``existing_comment_id``.
        - ``supports_approve=False``: 5/5 verdict is published without calling
          ``approve_pr``.
        """
        return self._CAPABILITIES

    def get_pr(self, pr_ref: str) -> PRInfo:
        """Fetch PR/MR metadata and populate all ``PRInfo`` fields.

        Expected fields:
        - ``id`` (str), ``number`` (int), ``title`` (str), ``body`` (str), ``url`` (str)
        - ``state`` (e.g. ``"OPEN"``, ``"CLOSED"``, ``"MERGED"``), ``is_draft`` (bool)
        - ``author_login`` (str), ``base_branch`` (str), ``head_branch`` (str)
        - ``base_sha`` (full 40-char hex SHA), ``head_sha`` (full 40-char hex SHA)
        - ``merge_commit_sha`` (str | None), ``merged_at`` (ISO-8601 UTC str | None)
        """
        raise NotImplementedError("Implement get_pr() for your intranet Git platform")

    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
        """Fetch the PR head commit into ``repo_root`` and return its full ``head_sha``.

        Typically runs ``git fetch origin <platform-pr-ref>:refs/csr/pr-<id>``
        (with force-update) and returns ``git rev-parse refs/csr/pr-<id>``.
        """
        raise NotImplementedError("Implement fetch_pr_head() for your intranet Git platform")

    def get_pr_diff(
        self,
        pr_ref: str,
        base_sha: str | None = None,
        head_sha: str | None = None,
    ) -> str:
        """Return unified diff text for the PR or ``base_sha..head_sha`` commit range.

        When both ``base_sha`` and ``head_sha`` are provided, return the diff
        between those two commits (used for incremental reviews and Skill 2's
        squash/rebase-safe adoption check). Otherwise return the full PR diff.
        """
        raise NotImplementedError("Implement get_pr_diff() for your intranet Git platform")

    def list_pr_comments(self, pr_ref: str) -> list[PRComment]:
        """Return top-level PR comments with ``id``, ``author_login``, ``body``, ``created_at``.

        Populate ``reactions`` when ``supports_reactions=True``; return ``[]`` for
        each comment's ``reactions`` when ``supports_reactions=False``.
        """
        raise NotImplementedError("Implement list_pr_comments() for your intranet Git platform")

    def list_review_threads(self, pr_ref: str) -> list[ReviewThread]:
        """Return inline review threads with ``id``, ``path``, ``line``, ``comments``.

        If ``supports_inline_comments=False``, return ``[]``. If
        ``supports_thread_resolution=False``, set ``is_resolved=False``.
        """
        raise NotImplementedError("Implement list_review_threads() for your intranet Git platform")

    def post_pr_comment(
        self,
        pr_ref: str,
        body: str,
        existing_comment_id: str | None = None,
    ) -> str:
        """Create or update a top-level PR comment and return the comment ID.

        If ``existing_comment_id`` is provided and ``supports_comment_edit=True``,
        update that comment in place and return ``existing_comment_id``.
        If ``supports_comment_edit=False``, always create a new comment and return
        the newly created comment ID.
        """
        raise NotImplementedError("Implement post_pr_comment() for your intranet Git platform")

    def post_inline_comments(
        self,
        pr_ref: str,
        commit_sha: str,
        comments: list[InlineComment],
    ) -> list[str]:
        """Post line-level comments anchored to ``commit_sha`` and return created IDs.

        If ``supports_inline_comments=False``, fall back to formatting the items
        into a grouped top-level comment via ``post_pr_comment`` and return ``[id]``.
        """
        raise NotImplementedError("Implement post_inline_comments() for your intranet Git platform")

    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
        """Submit an approval review for ``commit_sha``.

        If ``supports_approve=False``, raise ``SCMError`` when called directly
        (callers check ``capabilities().supports_approve`` before invoking).
        """
        raise NotImplementedError("Implement approve_pr() for your intranet Git platform")

    def list_merged_prs(
        self,
        target_branch: str,
        since_iso: str,
        until_iso: str,
    ) -> list[PRInfo]:
        """Return PRs merged into ``target_branch`` within ``[since_iso, until_iso]`` UTC.

        Ensure ``base_branch == target_branch``, ``state == "MERGED"``, and
        ``merged_at`` falls inclusively between ``since_iso`` and ``until_iso``.
        """
        raise NotImplementedError("Implement list_merged_prs() for your intranet Git platform")

    def add_comment_reaction(
        self,
        pr_ref: str,
        comment_id: str,
        reaction: str,
        *,
        is_review_comment: bool = True,
    ) -> None:
        """Add a ``+1`` or ``-1`` reaction to a review or PR comment.

        If ``supports_reactions=False``, raise ``SCMError`` when called directly
        (CLI callers automatically degrade to thread/PR replies).
        """
        raise NotImplementedError("Implement add_comment_reaction() for your intranet Git platform")

    def reply_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
        body: str,
    ) -> str:
        """Reply to an inline review thread and return the created reply comment ID.

        If ``supports_inline_comments=False``, CLI callers fall back to ``post_pr_comment``.
        """
        raise NotImplementedError("Implement reply_review_thread() for your intranet Git platform")

    def resolve_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
    ) -> None:
        """Mark an inline review thread as resolved.

        If ``supports_thread_resolution=False``, raise ``SCMError`` when called directly
        (CLI callers automatically degrade to a resolution reply).
        """
        raise NotImplementedError("Implement resolve_review_thread() for your intranet Git platform")
