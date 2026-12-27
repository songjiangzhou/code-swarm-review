"""Abstract SCM adapter contract and error types."""

from __future__ import annotations

from abc import ABC, abstractmethod

from core.models import InlineComment, PRComment, PRInfo, ReviewThread, SCMCapabilities


class SCMError(RuntimeError):
    """Raised when an SCM host API or Git transport operation fails."""


class SCMAdapter(ABC):
    """Abstract decoupling boundary for all Git-hosting platform operations."""

    @abstractmethod
    def capabilities(self) -> SCMCapabilities:
        """Return immutable capability flags supported by this SCM platform."""

    @abstractmethod
    def get_pr(self, pr_ref: str) -> PRInfo:
        """Fetch normalized metadata for the pull/merge request identified by ``pr_ref``."""

    @abstractmethod
    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
        """Fetch the PR head commit into ``repo_root`` and return its full commit SHA."""

    @abstractmethod
    def get_pr_diff(
        self,
        pr_ref: str,
        base_sha: str | None = None,
        head_sha: str | None = None,
    ) -> str:
        """Return unified diff text for the full PR or the ``base_sha..head_sha`` range."""

    @abstractmethod
    def list_pr_comments(self, pr_ref: str) -> list[PRComment]:
        """List top-level PR comments, including reactions when supported."""

    @abstractmethod
    def list_review_threads(self, pr_ref: str) -> list[ReviewThread]:
        """List inline review threads with resolution status and comment reactions."""

    @abstractmethod
    def post_pr_comment(
        self,
        pr_ref: str,
        body: str,
        existing_comment_id: str | None = None,
    ) -> str:
        """Post a top-level PR comment (or update in place if supported) and return its ID."""

    @abstractmethod
    def post_inline_comments(
        self,
        pr_ref: str,
        commit_sha: str,
        comments: list[InlineComment],
    ) -> list[str]:
        """Post line-level review comments (or grouped fallback) and return created IDs."""

    @abstractmethod
    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
        """Submit an approval review for ``commit_sha`` when ``supports_approve`` is True."""

    @abstractmethod
    def list_merged_prs(
        self,
        target_branch: str,
        since_iso: str,
        until_iso: str,
    ) -> list[PRInfo]:
        """List PRs merged into ``target_branch`` within ``[since_iso, until_iso]`` UTC."""

    def add_comment_reaction(
        self,
        pr_ref: str,
        comment_id: str,
        reaction: str,
        *,
        is_review_comment: bool = True,
    ) -> None:
        """Add a thumbs-up (``+1``) or thumbs-down (``-1``) reaction to a PR/review comment."""
        raise SCMError("add_comment_reaction is not supported by this adapter")

    def reply_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
        body: str,
    ) -> str:
        """Post a reply inside an existing review thread and return the created comment ID."""
        raise SCMError("reply_review_thread is not supported by this adapter")

    def resolve_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
    ) -> None:
        """Mark an existing review thread as resolved when ``supports_thread_resolution`` is True."""
        raise SCMError("resolve_review_thread is not supported by this adapter")

    def get_viewer_login(self) -> str | None:
        """Return the authenticated SCM user login, or ``None`` when unavailable."""
        return None

    def fetch_commit(self, repo_root: str, sha: str) -> bool:
        """Best-effort fetch of a specific commit SHA into ``repo_root``; return True if fetched."""
        del repo_root, sha
        return False
