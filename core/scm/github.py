"""GitHub SCMAdapter implementation backed by the ``gh`` CLI (REST + GraphQL)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from core.git_ops import run_git
from core.models import (
    InlineComment,
    PRComment,
    PRInfo,
    Reaction,
    ReviewThread,
    SCMCapabilities,
)
from core.scm.base import SCMAdapter, SCMError
from core.scm.github_queries import (
    ADD_REACTION_MUTATION,
    ADD_THREAD_REPLY_MUTATION,
    COMMENT_ID_RE,
    COMMENT_REACTIONS_QUERY,
    MERGED_PR_PAGE_LIMIT,
    PR_NUMBER_RE,
    PR_URL_RE,
    PR_VIEW_FIELDS,
    RESOLVE_REVIEW_THREAD_MUTATION,
    REVIEW_THREADS_QUERY,
    SHA_RE,
    THREAD_COMMENTS_QUERY,
    as_dict,
    normalize_reaction_content,
    normalize_write_reaction,
    parse_iso,
    parse_json,
    parse_paginated_json_array,
    reaction_to_graphql_enum,
    validate_branch,
    validate_comment_id,
    validate_node_id,
    validate_repo_slug,
    validate_sha,
)

CommandRunner = Callable[[list[str], str | None], str]

_PR_VIEW_FIELDS = PR_VIEW_FIELDS
_PR_NUMBER_RE = PR_NUMBER_RE
_PR_URL_RE = PR_URL_RE
_SHA_RE = SHA_RE
_MERGED_PR_PAGE_LIMIT = MERGED_PR_PAGE_LIMIT
_REVIEW_THREADS_QUERY = REVIEW_THREADS_QUERY
_THREAD_COMMENTS_QUERY = THREAD_COMMENTS_QUERY
_COMMENT_REACTIONS_QUERY = COMMENT_REACTIONS_QUERY
_as_dict = as_dict
_validate_repo_slug = validate_repo_slug
_validate_sha = validate_sha
_validate_comment_id = validate_comment_id
_validate_branch = validate_branch
_parse_iso = parse_iso
_normalize_reaction_content = normalize_reaction_content
_parse_json = parse_json
_parse_paginated_json_array = parse_paginated_json_array

class _NonAncestorError(SCMError):
    """Internal marker for confirmed non-ancestor compare results (skip local fallback)."""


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
        self._viewer_login: str | None = None
        self._viewer_login_loaded: bool = False
        if self.options.get("repo") is not None:
            parsed = _validate_repo_slug(self.options["repo"])
            self._configured_repo = parsed
            self._resolved_repo = parsed

    def capabilities(self) -> SCMCapabilities:
        return self._CAPABILITIES

    def _default_runner(self, args: list[str], stdin_text: str | None = None) -> str:
        if args and args[0] == "git":
            if len(args) >= 3 and args[1] == "-C":
                proc = run_git(args[2], args[3:], errors="replace", input_text=stdin_text)
            else:
                proc = run_git(self.repo_root, args[1:], errors="replace", input_text=stdin_text)
        else:
            proc = subprocess.run(
                args,
                input=stdin_text,
                cwd=self.repo_root,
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

    def fetch_commit(self, repo_root: str, sha: str) -> bool:
        if not isinstance(repo_root, str) or not repo_root.strip():
            raise ValueError(f"Invalid repo_root: {repo_root!r}")
        target = _validate_sha(sha, "sha")
        try:
            self._run(["git", "-C", repo_root, "fetch", "--no-tags", "origin", target])
            return True
        except SCMError:
            return False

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

    def get_viewer_login(self) -> str | None:
        if self._viewer_login_loaded:
            return self._viewer_login
        self._viewer_login_loaded = True
        try:
            data = _parse_json(self._run(["gh", "api", "user"]), "gh api user")
        except SCMError:
            self._viewer_login = None
            return None
        raw_login = data.get("login") if isinstance(data, dict) else None
        self._viewer_login = raw_login.strip() if isinstance(raw_login, str) and raw_login.strip() else None
        return self._viewer_login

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

    def add_comment_reaction(
        self,
        pr_ref: str,
        comment_id: str,
        reaction: str,
        *,
        is_review_comment: bool = True,
    ) -> None:
        number = self._extract_pr_number(pr_ref)
        normalized = normalize_write_reaction(reaction)
        if not isinstance(comment_id, str) or not comment_id:
            raise ValueError(f"Invalid GitHub comment ID: {comment_id!r}")
        if COMMENT_ID_RE.match(comment_id):
            owner, repo = self._resolve_repo()
            endpoint = (
                f"repos/{owner}/{repo}/pulls/comments/{comment_id}/reactions"
                if is_review_comment
                else f"repos/{owner}/{repo}/issues/comments/{comment_id}/reactions"
            )
            payload = json.dumps({"content": normalized})
            self._run(
                ["gh", "api", "-X", "POST", endpoint, "--input", "-"],
                stdin_text=payload,
            )
            return

        node_id = validate_node_id(comment_id, "comment_id")
        gql_content = reaction_to_graphql_enum(normalized)
        payload_data = self._run_graphql(
            ADD_REACTION_MUTATION,
            {"subjectId": node_id, "content": gql_content},
            f"graphql addReaction on PR {number} comment {node_id}",
        )
        reaction_obj = _as_dict(_as_dict(payload_data.get("data")).get("addReaction")).get(
            "reaction"
        )
        if not isinstance(reaction_obj, dict):
            raise SCMError(
                f"Missing addReaction data in GraphQL response for comment {node_id}"
            )

    def reply_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
        body: str,
    ) -> str:
        number = self._extract_pr_number(pr_ref)
        tid = validate_node_id(thread_id, "thread_id")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Review thread reply body must be a non-empty string")
        payload_data = self._run_graphql(
            ADD_THREAD_REPLY_MUTATION,
            {"threadId": tid, "body": body},
            f"graphql addPullRequestReviewThreadReply on PR {number} thread {tid}",
        )
        comment_obj = _as_dict(
            _as_dict(payload_data.get("data")).get("addPullRequestReviewThreadReply")
        ).get("comment")
        reply_id = _as_dict(comment_obj).get("id")
        if not isinstance(reply_id, str) or not reply_id.strip():
            raise SCMError(
                f"Missing reply comment id in GraphQL response for thread {tid}"
            )
        return reply_id

    def resolve_review_thread(
        self,
        pr_ref: str,
        thread_id: str,
    ) -> None:
        number = self._extract_pr_number(pr_ref)
        tid = validate_node_id(thread_id, "thread_id")
        payload_data = self._run_graphql(
            RESOLVE_REVIEW_THREAD_MUTATION,
            {"threadId": tid},
            f"graphql resolveReviewThread on PR {number} thread {tid}",
        )
        thread_obj = _as_dict(
            _as_dict(payload_data.get("data")).get("resolveReviewThread")
        ).get("thread")
        if not isinstance(thread_obj, dict) or thread_obj.get("isResolved") is not True:
            raise SCMError(
                f"GitHub did not confirm resolution for review thread {tid}"
            )
