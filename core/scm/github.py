"""GitHub SCMAdapter implementation backed by the ``gh`` CLI (REST + GraphQL)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from core.models import (
    InlineComment,
    PRComment,
    PRInfo,
    Reaction,
    ReviewThread,
    SCMCapabilities,
)
from core.scm.base import SCMAdapter, SCMError

CommandRunner = Callable[[list[str], str | None], str]

_PR_VIEW_FIELDS = (
    "number,id,title,body,url,state,isDraft,author,"
    "baseRefName,headRefName,baseRefOid,headRefOid,mergeCommit,mergedAt"
)

_PR_NUMBER_RE = re.compile(r"\A[1-9][0-9]*\Z")
_PR_URL_RE = re.compile(
    r"\Ahttps://[A-Za-z0-9.-]+(?::[0-9]+)?/"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)"
    r"(?:/(?:files|commits|checks))?/?(?:[?#][^\s\x00-\x1f\x7f]*)?\Z"
)
_SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")
_REPO_PART_RE = re.compile(r"\A[A-Za-z0-9_.-]+\Z")
_COMMENT_ID_RE = re.compile(r"\A[1-9][0-9]*\Z")
_BRANCH_FORBIDDEN_CHARS = frozenset('~^:?*[\\"')
_MERGED_PR_PAGE_LIMIT = 200


class _NonAncestorError(SCMError):
    """Internal marker for confirmed non-ancestor compare results (skip local fallback)."""


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}

_REACTION_CONTENT_MAP: dict[str, str] = {
    "THUMBS_UP": "+1",
    "THUMBS_DOWN": "-1",
    "LAUGH": "laugh",
    "HOORAY": "hooray",
    "CONFUSED": "confused",
    "HEART": "heart",
    "ROCKET": "rocket",
    "EYES": "eyes",
}

_REVIEW_THREADS_QUERY = """\
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 50, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          startLine
          originalLine
          originalStartLine
          comments(first: 50) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              url
              author {
                login
              }
              body
              createdAt
              reactions(first: 50) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  content
                  user {
                    login
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}"""

_THREAD_COMMENTS_QUERY = """\
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          url
          author {
            login
          }
          body
          createdAt
          reactions(first: 50) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              content
              user {
                login
              }
            }
          }
        }
      }
    }
  }
}"""

_COMMENT_REACTIONS_QUERY = """\
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on PullRequestReviewComment {
      reactions(first: 50, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          content
          user {
            login
          }
        }
      }
    }
  }
}"""


def _validate_repo_slug(repo_slug: str) -> tuple[str, str]:
    if not isinstance(repo_slug, str) or repo_slug.count("/") != 1:
        raise ValueError(f"Invalid GitHub repository slug: {repo_slug!r}")
    owner, repo = repo_slug.split("/", 1)
    for part in (owner, repo):
        if (
            not part
            or part.startswith("-")
            or part in (".", "..")
            or not _REPO_PART_RE.match(part)
        ):
            raise ValueError(f"Invalid GitHub repository slug: {repo_slug!r}")
    return owner, repo


def _validate_sha(sha: str, label: str = "sha") -> str:
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise ValueError(f"Invalid {label}: {sha!r}")
    return sha


def _validate_comment_id(comment_id: str) -> str:
    if not isinstance(comment_id, str) or not _COMMENT_ID_RE.match(comment_id):
        raise ValueError(f"Invalid GitHub comment ID: {comment_id!r}")
    return comment_id


def _validate_branch(branch: str) -> str:
    if (
        not isinstance(branch, str)
        or not branch
        or branch.startswith("-")
        or branch.startswith("/")
        or branch.endswith("/")
        or branch.endswith(".")
        or branch.endswith(".lock")
        or ".." in branch
        or "//" in branch
        or "@{" in branch
        or any(
            ch.isspace()
            or ord(ch) < 32
            or ord(ch) == 127
            or ch in _BRANCH_FORBIDDEN_CHARS
            for ch in branch
        )
    ):
        raise ValueError(f"Invalid branch name: {branch!r}")
    return branch


def _parse_iso(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid ISO-8601 timestamp: {ts!r}")
    normalized = ts.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_reaction_content(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    stripped = raw.strip()
    upper = stripped.upper()
    if upper in _REACTION_CONTENT_MAP:
        return _REACTION_CONTENT_MAP[upper]
    return stripped.lower()


def _parse_json(raw: str, context: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SCMError(f"Failed to parse JSON for {context}: {exc}") from exc


def _parse_paginated_json_array(raw: str, context: str) -> list[Any]:
    """Parse single or concatenated JSON arrays emitted by ``gh api --paginate``."""
    stripped = raw.strip()
    if not stripped:
        return []
    decoder = json.JSONDecoder()
    idx = 0
    length = len(stripped)
    items: list[Any] = []
    while idx < length:
        while idx < length and stripped[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            page, next_idx = decoder.raw_decode(stripped, idx)
        except json.JSONDecodeError as exc:
            raise SCMError(f"Failed to parse paginated JSON for {context}: {exc}") from exc
        if not isinstance(page, list):
            raise SCMError(
                f"Expected JSON array page for {context}, got {type(page).__name__}"
            )
        items.extend(page)
        idx = next_idx
    return items


class GitHubAdapter(SCMAdapter):
    """GitHub ``SCMAdapter`` using ``gh`` CLI (REST + GraphQL) and ``git``.

    Args:
        repo_root: Local repository path used as working directory for ``gh``
            and default ``git`` commands.
        options: Optional provider configuration. Supports ``"repo"`` as
            ``"owner/repo"`` to override ``gh repo view`` discovery.
        runner: Optional command execution callable ``(args, stdin_text) -> str``
            for tests or custom subprocess wrappers. Defaults to ``subprocess.run``
            with ``encoding="utf-8"``.
    """

    _CAPABILITIES = SCMCapabilities()

    def __init__(
        self,
        repo_root: str,
        options: dict[str, Any] | None = None,
        runner: CommandRunner | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.options = dict(options or {})
        self._runner: CommandRunner = runner or self._default_runner
        self._configured_repo: tuple[str, str] | None = None
        self._resolved_repo: tuple[str, str] | None = None
        if self.options.get("repo") is not None:
            parsed = _validate_repo_slug(self.options["repo"])
            self._configured_repo = parsed
            self._resolved_repo = parsed

    def capabilities(self) -> SCMCapabilities:
        return self._CAPABILITIES

    def _default_runner(self, args: list[str], stdin_text: str | None = None) -> str:
        cwd = None if (args and args[0] == "git" and "-C" in args[1:3]) else self.repo_root
        proc = subprocess.run(
            args,
            input=stdin_text,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SCMError(
                f"Command failed ({proc.returncode}): {' '.join(args)}"
                + (f": {detail}" if detail else "")
            )
        return proc.stdout

    def _run(self, args: list[str], stdin_text: str | None = None) -> str:
        try:
            return self._runner(args, stdin_text)
        except SCMError:
            raise
        except subprocess.CalledProcessError as exc:
            raw_detail = (
                exc.stderr
                if isinstance(exc.stderr, str) and exc.stderr
                else (exc.stdout if isinstance(exc.stdout, str) else "")
            )
            detail = raw_detail.strip()
            raise SCMError(
                f"Command failed ({exc.returncode}): {' '.join(args)}"
                + (f": {detail}" if detail else "")
            ) from exc
        except UnicodeDecodeError as exc:
            raise SCMError(
                f"Failed to decode output from command {' '.join(args)}: {exc}"
            ) from exc
        except OSError as exc:
            raise SCMError(f"Failed to execute command {' '.join(args)}: {exc}") from exc

    def _resolve_repo(self) -> tuple[str, str]:
        if self._resolved_repo is not None:
            return self._resolved_repo
        raw = self._run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]
        ).strip()
        try:
            parsed = _validate_repo_slug(raw)
        except ValueError as exc:
            raise SCMError(f"Unable to resolve GitHub owner/repo: {exc}") from exc
        self._resolved_repo = parsed
        return parsed

    def _repo_cli_args(self) -> list[str]:
        if self._configured_repo is None:
            return []
        owner, repo = self._configured_repo
        return ["--repo", f"{owner}/{repo}"]

    def _extract_pr_number(self, pr_ref: str) -> int:
        if not isinstance(pr_ref, str) or not pr_ref or pr_ref.startswith("-"):
            raise ValueError(f"Invalid GitHub PR reference: {pr_ref!r}")
        if _PR_NUMBER_RE.match(pr_ref):
            return int(pr_ref)
        url_match = _PR_URL_RE.match(pr_ref)
        if url_match:
            owner, repo, number_str = url_match.groups()
            owner, repo = _validate_repo_slug(f"{owner}/{repo}")
            expected_owner, expected_repo = self._resolve_repo()
            if (owner.lower(), repo.lower()) != (
                expected_owner.lower(),
                expected_repo.lower(),
            ):
                raise SCMError(
                    f"PR URL repo {owner}/{repo} does not match repository "
                    f"{expected_owner}/{expected_repo}"
                )
            return int(number_str)
        raise ValueError(f"Invalid GitHub PR reference: {pr_ref!r}")

    def _fetch_rest_pr(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        raw = self._run(["gh", "api", f"repos/{owner}/{repo}/pulls/{number}"])
        data = _parse_json(raw, f"pulls/{number}")
        if not isinstance(data, dict):
            raise SCMError(f"Expected JSON object for pulls/{number}, got {type(data).__name__}")
        return data

    def _build_pr_info(self, view_data: dict[str, Any], rest_data: dict[str, Any]) -> PRInfo:
        rest_base = _as_dict(rest_data.get("base"))
        rest_head = _as_dict(rest_data.get("head"))
        merged_at = view_data.get("mergedAt") or rest_data.get("merged_at") or None
        state = str(view_data.get("state") or rest_data.get("state") or "").upper()
        if state == "CLOSED" and merged_at:
            state = "MERGED"
        base_sha = str(rest_base.get("sha") or view_data.get("baseRefOid") or "")
        head_sha = str(rest_head.get("sha") or view_data.get("headRefOid") or "")
        merge_commit_sha = (
            _as_dict(view_data.get("mergeCommit")).get("oid")
            or (rest_data.get("merge_commit_sha") if state == "MERGED" else None)
            or None
        )
        author_login = str(
            _as_dict(view_data.get("author")).get("login")
            or _as_dict(rest_data.get("user")).get("login")
            or ""
        )
        raw_number = view_data.get("number")
        if raw_number is None:
            raw_number = rest_data.get("number")
        if isinstance(raw_number, bool) or raw_number is None:
            raise SCMError(f"GitHub PR response missing valid number: {raw_number!r}")
        try:
            number = int(raw_number)
        except (TypeError, ValueError) as exc:
            raise SCMError(f"GitHub PR response has invalid number {raw_number!r}") from exc
        raw_is_draft = view_data.get("isDraft")
        if raw_is_draft is None:
            raw_is_draft = rest_data.get("draft", False)
        return PRInfo(
            id=str(view_data.get("id") or rest_data.get("node_id") or number),
            number=number,
            title=str(view_data.get("title") or rest_data.get("title") or ""),
            body=str(
                view_data.get("body")
                if view_data.get("body") is not None
                else (rest_data.get("body") or "")
            ),
            url=str(view_data.get("url") or rest_data.get("html_url") or ""),
            state=state,
            is_draft=bool(raw_is_draft),
            author_login=author_login,
            base_branch=str(view_data.get("baseRefName") or rest_base.get("ref") or ""),
            head_branch=str(view_data.get("headRefName") or rest_head.get("ref") or ""),
            base_sha=base_sha,
            head_sha=head_sha,
            merge_commit_sha=merge_commit_sha,
            merged_at=merged_at,
        )

    def get_pr(self, pr_ref: str) -> PRInfo:
        number = self._extract_pr_number(pr_ref)
        cmd = ["gh", "pr", "view", str(number), *self._repo_cli_args(), "--json", _PR_VIEW_FIELDS]
        view_data = _parse_json(self._run(cmd), f"gh pr view {number}")
        if not isinstance(view_data, dict):
            raise SCMError(f"Expected JSON object for gh pr view {number}")
        owner, repo = self._resolve_repo()
        rest_data = self._fetch_rest_pr(owner, repo, number)
        return self._build_pr_info(view_data, rest_data)

    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
        number = self._extract_pr_number(pr_ref)
        if not isinstance(repo_root, str) or not repo_root.strip():
            raise ValueError(f"Invalid repo_root: {repo_root!r}")
        local_ref = f"refs/csr/pr-{number}"
        self._run(
            [
                "git",
                "-C",
                repo_root,
                "fetch",
                "origin",
                f"+refs/pull/{number}/head:{local_ref}",
            ]
        )
        sha = self._run(["git", "-C", repo_root, "rev-parse", local_ref]).strip()
        if not _SHA_RE.match(sha):
            raise SCMError(f"git rev-parse returned invalid SHA for {local_ref}: {sha!r}")
        return sha

    def get_pr_diff(
        self,
        pr_ref: str,
        base_sha: str | None = None,
        head_sha: str | None = None,
    ) -> str:
        number = self._extract_pr_number(pr_ref)
        if (base_sha is None) != (head_sha is None):
            raise ValueError("Both base_sha and head_sha must be provided together")
        if base_sha is not None and head_sha is not None:
            base = _validate_sha(base_sha, "base_sha")
            head = _validate_sha(head_sha, "head_sha")
            owner, repo = self._resolve_repo()
            try:
                meta_raw = self._run(
                    ["gh", "api", f"repos/{owner}/{repo}/compare/{base}...{head}"]
                )
                meta = _parse_json(meta_raw, f"compare/{base}...{head}")
                if not isinstance(meta, dict):
                    raise SCMError(
                        f"Expected JSON object from compare/{base}...{head}, "
                        f"got {type(meta).__name__}"
                    )
                status = str(meta.get("status") or "").strip().lower()
                if status in ("diverged", "behind"):
                    raise _NonAncestorError(
                        f"base_sha is not an ancestor of head_sha (diverged/rebased): status={status}"
                    )
                if status not in ("ahead", "identical"):
                    raise SCMError(
                        f"Unexpected compare status for {base}...{head}: {status!r}"
                    )
                return self._run(
                    [
                        "gh",
                        "api",
                        "-H",
                        "Accept: application/vnd.github.v3.diff",
                        f"repos/{owner}/{repo}/compare/{base}...{head}",
                    ]
                )
            except _NonAncestorError:
                raise
            except SCMError as compare_exc:
                try:
                    self._run(
                        [
                            "git",
                            "-C",
                            self.repo_root,
                            "merge-base",
                            "--is-ancestor",
                            base,
                            head,
                        ]
                    )
                    return self._run(
                        ["git", "-C", self.repo_root, "diff", f"{base}..{head}"]
                    )
                except SCMError as git_exc:
                    raise SCMError(
                        f"Failed to fetch range diff {base}..{head}: "
                        f"compare failed ({compare_exc}); local git diff failed ({git_exc})"
                    ) from git_exc

        cmd = ["gh", "pr", "diff", str(number), *self._repo_cli_args()]
        return self._run(cmd)

    def list_pr_comments(self, pr_ref: str) -> list[PRComment]:
        number = self._extract_pr_number(pr_ref)
        owner, repo = self._resolve_repo()
        raw_comments = self._run(
            ["gh", "api", "--paginate", f"repos/{owner}/{repo}/issues/{number}/comments"]
        )
        items = _parse_paginated_json_array(raw_comments, f"issues/{number}/comments")
        comments: list[PRComment] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                comment_id = _validate_comment_id(str(item.get("id", "")))
            except ValueError as exc:
                raise SCMError(
                    f"GitHub comment response for PR {number} has invalid id: {item.get('id')!r}"
                ) from exc
            raw_reactions = item.get("reactions")
            reactions: list[Reaction] = []
            should_fetch_reactions = not (
                isinstance(raw_reactions, dict) and raw_reactions.get("total_count") == 0
            )
            if should_fetch_reactions:
                raw_rx = self._run(
                    [
                        "gh",
                        "api",
                        "--paginate",
                        f"repos/{owner}/{repo}/issues/comments/{comment_id}/reactions",
                    ]
                )
                rx_items = _parse_paginated_json_array(
                    raw_rx, f"issues/comments/{comment_id}/reactions"
                )
                for rx in rx_items:
                    if not isinstance(rx, dict):
                        continue
                    reactions.append(
                        Reaction(
                            content=_normalize_reaction_content(str(rx.get("content") or "")),
                            user_login=str(_as_dict(rx.get("user")).get("login") or ""),
                        )
                    )
            comments.append(
                PRComment(
                    id=comment_id,
                    author_login=str(_as_dict(item.get("user")).get("login") or ""),
                    body=str(item.get("body") or ""),
                    created_at=str(item.get("created_at") or ""),
                    reactions=reactions,
                    url=(str(item.get("html_url") or "").strip() or None),
                )
            )
        return comments

    def _run_graphql(
        self,
        query: str,
        variables: dict[str, Any],
        context: str,
    ) -> dict[str, Any]:
        cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
        for key, value in variables.items():
            if value is None:
                continue
            flag = "-F" if isinstance(value, int) and not isinstance(value, bool) else "-f"
            cmd.extend([flag, f"{key}={value}"])
        payload = _parse_json(self._run(cmd), context)
        if not isinstance(payload, dict):
            raise SCMError(f"Expected JSON object from GitHub GraphQL query ({context})")
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            messages = "; ".join(
                str(err.get("message") if isinstance(err, dict) else err)
                for err in errors
            )
            raise SCMError(f"GitHub GraphQL error: {messages}")
        return payload

    @staticmethod
    def _next_cursor(
        page_info: Any,
        seen_cursors: set[str],
        context: str,
    ) -> str | None:
        if not isinstance(page_info, dict) or not page_info.get("hasNextPage"):
            return None
        end_cursor = page_info.get("endCursor")
        if not isinstance(end_cursor, str) or not end_cursor or end_cursor in seen_cursors:
            raise SCMError(f"Invalid pagination cursor in GraphQL {context}")
        seen_cursors.add(end_cursor)
        return end_cursor

    def _parse_comment_reactions(
        self,
        cnode: dict[str, Any],
        comment_id: str,
    ) -> list[Reaction]:
        reactions_conn = cnode.get("reactions") or {}
        if not isinstance(reactions_conn, dict):
            return []
        reactions: list[Reaction] = [
            Reaction(
                content=_normalize_reaction_content(str(rnode.get("content") or "")),
                user_login=str(_as_dict(rnode.get("user")).get("login") or ""),
            )
            for rnode in (reactions_conn.get("nodes") or [])
            if isinstance(rnode, dict)
        ]
        seen_cursors: set[str] = set()
        next_cursor = self._next_cursor(
            reactions_conn.get("pageInfo"),
            seen_cursors,
            f"reactions response for comment {comment_id}",
        )
        while next_cursor is not None:
            if not comment_id:
                raise SCMError("Missing comment id for paginated GraphQL reactions")
            payload = self._run_graphql(
                _COMMENT_REACTIONS_QUERY,
                {"id": comment_id, "cursor": next_cursor},
                f"graphql reactions for comment {comment_id}",
            )
            next_conn = _as_dict(_as_dict(payload.get("data")).get("node")).get("reactions")
            if not isinstance(next_conn, dict):
                raise SCMError(
                    f"Missing reactions data in GraphQL response for comment {comment_id}"
                )
            for rnode in next_conn.get("nodes") or []:
                if not isinstance(rnode, dict):
                    continue
                reactions.append(
                    Reaction(
                        content=_normalize_reaction_content(str(rnode.get("content") or "")),
                        user_login=str(_as_dict(rnode.get("user")).get("login") or ""),
                    )
                )
            next_cursor = self._next_cursor(
                next_conn.get("pageInfo"),
                seen_cursors,
                f"reactions response for comment {comment_id}",
            )
        return reactions

    def _parse_thread_comments(self, node: dict[str, Any], thread_id: str) -> list[PRComment]:
        comments_conn = node.get("comments") or {}
        if not isinstance(comments_conn, dict):
            return []
        thread_comments: list[PRComment] = []

        def _append_nodes(raw_nodes: Any) -> None:
            for cnode in raw_nodes or []:
                if not isinstance(cnode, dict):
                    continue
                comment_id = str(cnode.get("id") or "")
                thread_comments.append(
                    PRComment(
                        id=comment_id,
                        author_login=str(_as_dict(cnode.get("author")).get("login") or ""),
                        body=str(cnode.get("body") or ""),
                        created_at=str(cnode.get("createdAt") or ""),
                        reactions=self._parse_comment_reactions(cnode, comment_id),
                        url=(str(cnode.get("url") or "").strip() or None),
                    )
                )

        _append_nodes(comments_conn.get("nodes"))
        seen_cursors: set[str] = set()
        next_cursor = self._next_cursor(
            comments_conn.get("pageInfo"),
            seen_cursors,
            f"comments response for thread {thread_id}",
        )
        while next_cursor is not None:
            if not thread_id:
                raise SCMError("Missing thread id for paginated GraphQL comments")
            payload = self._run_graphql(
                _THREAD_COMMENTS_QUERY,
                {"id": thread_id, "cursor": next_cursor},
                f"graphql comments for thread {thread_id}",
            )
            next_conn = _as_dict(_as_dict(payload.get("data")).get("node")).get("comments")
            if not isinstance(next_conn, dict):
                raise SCMError(
                    f"Missing comments data in GraphQL response for thread {thread_id}"
                )
            _append_nodes(next_conn.get("nodes"))
            next_cursor = self._next_cursor(next_conn.get("pageInfo"), seen_cursors, f"comments response for thread {thread_id}")
        return thread_comments

    def list_review_threads(self, pr_ref: str) -> list[ReviewThread]:
        number = self._extract_pr_number(pr_ref)
        owner, repo = self._resolve_repo()
        threads: list[ReviewThread] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            payload = self._run_graphql(
                _REVIEW_THREADS_QUERY,
                {"owner": owner, "repo": repo, "number": number, "cursor": cursor},
                f"graphql reviewThreads for PR {number}",
            )
            review_threads = _as_dict(
                _as_dict(_as_dict(payload.get("data")).get("repository")).get("pullRequest")
            ).get("reviewThreads")
            if not isinstance(review_threads, dict):
                raise SCMError(
                    f"Missing reviewThreads data in GraphQL response for PR {number}"
                )

            for node in review_threads.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                thread_id = str(node.get("id") or "")
                line = node.get("line")
                start_line = node.get("startLine")
                if line is None:
                    line = node.get("originalLine")
                    if start_line is None:
                        start_line = node.get("originalStartLine")
                threads.append(
                    ReviewThread(
                        id=thread_id,
                        path=str(node.get("path") or ""),
                        line=line,
                        start_line=start_line,
                        is_resolved=bool(node.get("isResolved", False)),
                        is_outdated=bool(node.get("isOutdated", False)),
                        comments=self._parse_thread_comments(node, thread_id),
                    )
                )

            cursor = self._next_cursor(
                review_threads.get("pageInfo"),
                seen_cursors,
                f"reviewThreads response for PR {number}",
            )
            if cursor is None:
                break

        return threads

    def post_pr_comment(
        self,
        pr_ref: str,
        body: str,
        existing_comment_id: str | None = None,
    ) -> str:
        number = self._extract_pr_number(pr_ref)
        owner, repo = self._resolve_repo()
        payload = json.dumps({"body": body})
        if existing_comment_id is not None:
            comment_id = _validate_comment_id(existing_comment_id)
            raw = self._run(
                [
                    "gh",
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{owner}/{repo}/issues/comments/{comment_id}",
                    "--input",
                    "-",
                ],
                stdin_text=payload,
            )
            data = _parse_json(raw, f"update comment {comment_id}")
            if not isinstance(data, dict):
                raise SCMError(f"Expected JSON object updating comment {comment_id}")
            return str(data.get("id") or comment_id)

        raw = self._run(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/issues/{number}/comments",
                "--input",
                "-",
            ],
            stdin_text=payload,
        )
        data = _parse_json(raw, f"create comment on PR {number}")
        if not isinstance(data, dict) or data.get("id") is None:
            raise SCMError(f"GitHub response missing comment id for PR {number}")
        return str(data["id"])

    def post_inline_comments(
        self,
        pr_ref: str,
        commit_sha: str,
        comments: list[InlineComment],
    ) -> list[str]:
        number = self._extract_pr_number(pr_ref)
        sha = _validate_sha(commit_sha, "commit_sha")
        if not comments:
            return []

        payload_comments: list[dict[str, Any]] = []
        for item in comments:
            if not isinstance(item.path, str) or not item.path.strip():
                raise ValueError(f"Invalid inline comment path: {item.path!r}")
            if item.side not in ("LEFT", "RIGHT"):
                raise ValueError(f"Invalid inline comment side: {item.side!r}")
            if isinstance(item.line, bool) or not isinstance(item.line, int) or item.line <= 0:
                raise ValueError(f"Invalid inline comment line: {item.line!r}")
            entry: dict[str, Any] = {
                "path": item.path,
                "line": item.line,
                "side": item.side,
                "body": item.body,
            }
            if item.start_line is not None:
                if (
                    isinstance(item.start_line, bool)
                    or not isinstance(item.start_line, int)
                    or item.start_line <= 0
                    or item.start_line > item.line
                ):
                    raise ValueError(
                        f"Invalid inline comment start_line {item.start_line!r} for line {item.line!r}"
                    )
                if item.start_line < item.line:
                    entry["start_line"] = item.start_line
                    if item.side == "LEFT":
                        entry["start_side"] = "LEFT"
            payload_comments.append(entry)

        owner, repo = self._resolve_repo()
        payload = json.dumps(
            {
                "commit_id": sha,
                "event": "COMMENT",
                "comments": payload_comments,
            }
        )
        raw = self._run(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/pulls/{number}/reviews",
                "--input",
                "-",
            ],
            stdin_text=payload,
        )
        data = _parse_json(raw, f"create inline review on PR {number}")
        if not isinstance(data, dict):
            raise SCMError(f"Expected JSON object creating review on PR {number}")
        review_comments = data.get("comments")
        if isinstance(review_comments, list) and review_comments:
            comment_ids = [
                str(c["id"])
                for c in review_comments
                if isinstance(c, dict) and c.get("id") is not None
            ]
            if comment_ids:
                return comment_ids
        if data.get("id") is None:
            raise SCMError(f"GitHub response missing review id for PR {number}")
        return [str(data["id"])]

    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
        number = self._extract_pr_number(pr_ref)
        sha = _validate_sha(commit_sha, "commit_sha")
        owner, repo = self._resolve_repo()
        payload = json.dumps(
            {
                "commit_id": sha,
                "event": "APPROVE",
                "body": body,
            }
        )
        self._run(
            [
                "gh",
                "api",
                "-X",
                "POST",
                f"repos/{owner}/{repo}/pulls/{number}/reviews",
                "--input",
                "-",
            ],
            stdin_text=payload,
        )

    def list_merged_prs(
        self,
        target_branch: str,
        since_iso: str,
        until_iso: str,
    ) -> list[PRInfo]:
        branch = _validate_branch(target_branch)
        since_dt = _parse_iso(since_iso)
        until_dt = _parse_iso(until_iso)
        if since_dt > until_dt:
            raise ValueError(f"since_iso ({since_iso}) must be <= until_iso ({until_iso})")

        def _fetch_window(win_since: datetime, win_until: datetime) -> list[Any]:
            since_query = win_since.strftime("%Y-%m-%dT%H:%M:%SZ")
            until_query = win_until.strftime("%Y-%m-%dT%H:%M:%SZ")
            search_query = f"is:merged base:{branch} merged:{since_query}..{until_query}"
            cmd = [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--base",
                branch,
                "--search",
                search_query,
                "--limit",
                str(_MERGED_PR_PAGE_LIMIT),
                *self._repo_cli_args(),
                "--json",
                _PR_VIEW_FIELDS,
            ]
            raw = self._run(cmd)
            page_items = _parse_json(raw, f"gh pr list --base {branch}")
            if not isinstance(page_items, list):
                raise SCMError(
                    f"Expected JSON array from gh pr list, got {type(page_items).__name__}"
                )
            span_seconds = int((win_until - win_since).total_seconds())
            if len(page_items) >= _MERGED_PR_PAGE_LIMIT and span_seconds >= 1:
                mid = win_since + timedelta(seconds=span_seconds // 2)
                return _fetch_window(win_since, mid) + _fetch_window(
                    mid + timedelta(seconds=1), win_until
                )
            return page_items

        items = _fetch_window(
            since_dt.replace(microsecond=0),
            until_dt.replace(microsecond=0),
        )

        matched_views: list[tuple[int, dict[str, Any]]] = []
        seen_numbers: set[int] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("state") or "").upper() != "MERGED":
                continue
            if str(item.get("baseRefName") or "") != branch:
                continue
            merged_at = item.get("mergedAt")
            if not merged_at:
                continue
            try:
                merged_dt = _parse_iso(str(merged_at))
            except ValueError as exc:
                raise SCMError(
                    f"GitHub PR list returned invalid mergedAt timestamp: {merged_at!r}"
                ) from exc
            if not (since_dt <= merged_dt <= until_dt):
                continue
            raw_number = item.get("number")
            if isinstance(raw_number, bool) or raw_number is None:
                raise SCMError(
                    f"GitHub PR list item missing valid number: {raw_number!r}"
                )
            try:
                number = int(raw_number)
            except (TypeError, ValueError) as exc:
                raise SCMError(
                    f"GitHub PR list item has invalid number: {raw_number!r}"
                ) from exc
            if number in seen_numbers:
                continue
            seen_numbers.add(number)
            matched_views.append((number, item))

        if not matched_views:
            return []

        owner, repo = self._resolve_repo()
        results: list[PRInfo] = []
        for number, view_data in matched_views:
            rest_data = self._fetch_rest_pr(owner, repo, number)
            results.append(self._build_pr_info(view_data, rest_data))
        return results
