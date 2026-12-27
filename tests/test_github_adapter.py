"""Unit tests for GitHubAdapter using an injected fake command runner."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from core.config import SCMConfig
from core.models import InlineComment, SCMCapabilities
from core.scm import load_adapter
from core.scm.base import SCMAdapter, SCMError
from core.scm.github import GitHubAdapter

BASE_SHA = "1111111111111111111111111111111111111111"
HEAD_SHA = "2222222222222222222222222222222222222222"
MERGE_SHA = "3333333333333333333333333333333333333333"
OLD_HEAD_SHA = "4444444444444444444444444444444444444444"


class _FakeRunner:
    """Records (args, stdin_text) calls and returns scripted responses."""

    def __init__(self, handler: Any) -> None:
        self.calls: list[tuple[list[str], str | None]] = []
        self._handler = handler

    def __call__(self, args: list[str], stdin_text: str | None = None) -> str:
        self.calls.append((list(args), stdin_text))
        result = self._handler(args, stdin_text)
        if isinstance(result, Exception):
            raise result
        return result


class TestGitHubAdapter(unittest.TestCase):
    def _make_adapter(
        self,
        handler: Any,
        *,
        options: dict[str, Any] | None = None,
        repo_root: str = "/tmp/repo",
    ) -> tuple[GitHubAdapter, _FakeRunner]:
        runner = _FakeRunner(handler)
        adapter = GitHubAdapter(repo_root=repo_root, options=options, runner=runner)
        return adapter, runner

    def test_capabilities_and_plugin_loader_integration(self) -> None:
        adapter = load_adapter(SCMConfig(provider="github"), repo_root="/tmp/repo")
        self.assertIsInstance(adapter, SCMAdapter)
        self.assertIsInstance(adapter, GitHubAdapter)
        self.assertEqual(
            adapter.capabilities(),
            SCMCapabilities(
                supports_inline_comments=True,
                supports_suggestions=True,
                supports_reactions=True,
                supports_thread_resolution=True,
                supports_comment_edit=True,
                supports_approve=True,
            ),
        )

    def test_resolve_repo_from_options_and_gh_repo_view(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "repo", "view"]:
                return "octo-org/demo-repo\n"
            if args[:3] == ["gh", "pr", "diff"]:
                return "diff --git a/a.py b/a.py\n"
            if args[:3] == ["gh", "api", "repos/octo-org/demo-repo/pulls/42"]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler)
        diff1 = adapter.get_pr_diff("42")
        self.assertIn("diff --git", diff1)
        self.assertEqual(
            runner.calls[0][0],
            ["gh", "pr", "diff", "42"],
        )

        # Calling two repo-scoped operations resolves nameWithOwner once and caches it.
        adapter._resolve_repo()
        adapter._resolve_repo()
        repo_view_calls = [c for c in runner.calls if c[0][:3] == ["gh", "repo", "view"]]
        self.assertEqual(len(repo_view_calls), 1)
        self.assertEqual(
            repo_view_calls[0][0],
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        )

    def test_get_pr_parses_metadata_and_merge_commit_sha(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:4] == ["gh", "pr", "view", "42"]:
                self.assertIn(
                    "number,id,title,body,url,state,isDraft,author,baseRefName,headRefName,baseRefOid,headRefOid,mergeCommit,mergedAt",
                    args,
                )
                return json.dumps(
                    {
                        "number": 42,
                        "id": "PR_kwDO123",
                        "title": "Fix race condition",
                        "body": "Details here",
                        "url": "https://github.com/octo/repo/pull/42",
                        "state": "MERGED",
                        "isDraft": False,
                        "author": {"login": "alice"},
                        "baseRefName": "main",
                        "headRefName": "fix/race",
                        "baseRefOid": "0000000000000000000000000000000000000000",
                        "headRefOid": "9999999999999999999999999999999999999999",
                        "mergeCommit": {"oid": MERGE_SHA},
                        "mergedAt": "2026-12-24T12:34:56Z",
                    }
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/42"]:
                return json.dumps(
                    {
                        "base": {"sha": BASE_SHA},
                        "head": {"sha": HEAD_SHA},
                        "merge_commit_sha": MERGE_SHA,
                        "merged_at": "2026-12-24T12:34:56Z",
                        "user": {"login": "alice"},
                    }
                )
            if args[:4] == ["gh", "pr", "view", "43"]:
                return json.dumps(
                    {
                        "number": 43,
                        "id": "PR_kwDO456",
                        "title": "Open PR",
                        "body": "",
                        "url": "https://github.com/octo/repo/pull/43",
                        "state": "OPEN",
                        "isDraft": True,
                        "author": {"login": "bob"},
                        "baseRefName": "main",
                        "headRefName": "feat/draft",
                        "baseRefOid": BASE_SHA,
                        "headRefOid": HEAD_SHA,
                        "mergeCommit": None,
                        "mergedAt": None,
                    }
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/43"]:
                # Open PRs on GitHub REST expose a speculative test merge_commit_sha.
                return json.dumps(
                    {
                        "base": {"sha": BASE_SHA},
                        "head": {"sha": HEAD_SHA},
                        "merge_commit_sha": "5555555555555555555555555555555555555555",
                        "merged_at": None,
                        "user": {"login": "bob"},
                    }
                )
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        merged_pr = adapter.get_pr("42")
        self.assertEqual(merged_pr.id, "PR_kwDO123")
        self.assertEqual(merged_pr.number, 42)
        self.assertEqual(merged_pr.title, "Fix race condition")
        self.assertEqual(merged_pr.body, "Details here")
        self.assertEqual(merged_pr.url, "https://github.com/octo/repo/pull/42")
        self.assertEqual(merged_pr.state, "MERGED")
        self.assertFalse(merged_pr.is_draft)
        self.assertEqual(merged_pr.author_login, "alice")
        self.assertEqual(merged_pr.base_branch, "main")
        self.assertEqual(merged_pr.head_branch, "fix/race")
        # REST base.sha and head.sha win over gh pr view OIDs.
        self.assertEqual(merged_pr.base_sha, BASE_SHA)
        self.assertEqual(merged_pr.head_sha, HEAD_SHA)
        self.assertEqual(merged_pr.merge_commit_sha, MERGE_SHA)
        self.assertEqual(merged_pr.merged_at, "2026-12-24T12:34:56Z")

        open_pr = adapter.get_pr("43")
        self.assertTrue(open_pr.is_draft)
        self.assertEqual(open_pr.state, "OPEN")
        self.assertIsNone(open_pr.merge_commit_sha)
        self.assertIsNone(open_pr.merged_at)

        self.assertIn("--repo", runner.calls[0][0])
        self.assertIn("octo/repo", runner.calls[0][0])

    def test_get_pr_accepts_matching_url_and_rejects_mismatched_repo_url(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:4] == ["gh", "pr", "view", "42"]:
                return json.dumps(
                    {
                        "number": 42,
                        "id": "PR_42",
                        "title": "URL PR",
                        "body": "",
                        "url": "https://github.com/octo/repo/pull/42",
                        "state": "OPEN",
                        "isDraft": False,
                        "author": {"login": "alice"},
                        "baseRefName": "main",
                        "headRefName": "feat",
                    }
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/42"]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        pr = adapter.get_pr("https://github.com/octo/repo/pull/42")
        self.assertEqual(pr.number, 42)
        with self.assertRaises(SCMError):
            adapter.get_pr("https://github.com/other/repo/pull/42")

    def test_get_pr_url_mismatch_rejected_without_configured_repo(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args == ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]:
                return "octo/repo\n"
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options=None)
        with self.assertRaises(SCMError) as ctx:
            adapter.get_pr("https://github.com/other/repo/pull/42")
        self.assertIn("other/repo", str(ctx.exception))
        self.assertIn("octo/repo", str(ctx.exception))
        self.assertEqual(len(runner.calls), 1)

    def test_fetch_pr_head_uses_pull_ref_and_returns_sha(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:4] == ["git", "-C", "/tmp/work", "fetch"]:
                return ""
            if args == ["git", "-C", "/tmp/work", "rev-parse", "refs/csr/pr-42"]:
                return f"{HEAD_SHA}\n"
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        sha = adapter.fetch_pr_head("42", "/tmp/work")
        self.assertEqual(sha, HEAD_SHA)
        self.assertEqual(
            runner.calls,
            [
                (
                    [
                        "git",
                        "-C",
                        "/tmp/work",
                        "fetch",
                        "origin",
                        "+refs/pull/42/head:refs/csr/pr-42",
                    ],
                    None,
                ),
                (
                    ["git", "-C", "/tmp/work", "rev-parse", "refs/csr/pr-42"],
                    None,
                ),
            ],
        )

    def test_fetch_commit_success_failure_and_validation(self) -> None:
        fail_fetch = False

        def handler(args: list[str], stdin_text: str | None) -> str:
            if args == [
                "git",
                "-C",
                "/tmp/repo",
                "fetch",
                "--no-tags",
                "origin",
                OLD_HEAD_SHA,
            ]:
                if fail_fetch:
                    raise SCMError("fatal: couldn't find remote ref")
                return ""
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        self.assertTrue(adapter.fetch_commit("/tmp/repo", OLD_HEAD_SHA))

        fail_fetch = True
        self.assertFalse(adapter.fetch_commit("/tmp/repo", OLD_HEAD_SHA))

        with self.assertRaises(ValueError):
            adapter.fetch_commit("", OLD_HEAD_SHA)
        with self.assertRaises(ValueError):
            adapter.fetch_commit("/tmp/repo", "--upload-pack=evil")

    def test_get_pr_diff_full_and_commit_range_compare_api(self) -> None:
        fail_compare = False

        def handler(args: list[str], stdin_text: str | None) -> str:
            if args == ["gh", "pr", "diff", "42", "--repo", "octo/repo"]:
                return "diff --git a/full.py b/full.py\n+full\n"
            if args == [
                "gh",
                "api",
                f"repos/octo/repo/compare/{OLD_HEAD_SHA}...{HEAD_SHA}",
            ]:
                if fail_compare:
                    raise SCMError("compare 404")
                return json.dumps({"status": "ahead"})
            if args == [
                "gh",
                "api",
                "-H",
                "Accept: application/vnd.github.v3.diff",
                f"repos/octo/repo/compare/{OLD_HEAD_SHA}...{HEAD_SHA}",
            ]:
                if fail_compare:
                    raise SCMError("compare 404")
                return "diff --git a/inc.py b/inc.py\n+inc\n"
            if args == [
                "git",
                "-C",
                "/tmp/repo",
                "merge-base",
                "--is-ancestor",
                OLD_HEAD_SHA,
                HEAD_SHA,
            ]:
                return ""
            if args == [
                "git",
                "-C",
                "/tmp/repo",
                "diff",
                f"{OLD_HEAD_SHA}..{HEAD_SHA}",
            ]:
                return "diff --git a/local.py b/local.py\n+local\n"
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        self.assertIn("full.py", adapter.get_pr_diff("42"))
        self.assertIn(
            "inc.py",
            adapter.get_pr_diff("42", base_sha=OLD_HEAD_SHA, head_sha=HEAD_SHA),
        )

        fail_compare = True
        self.assertIn(
            "local.py",
            adapter.get_pr_diff("42", base_sha=OLD_HEAD_SHA, head_sha=HEAD_SHA),
        )

        with self.assertRaises(ValueError):
            adapter.get_pr_diff("42", base_sha=OLD_HEAD_SHA)
        with self.assertRaises(ValueError):
            adapter.get_pr_diff("42", head_sha=HEAD_SHA)

    def test_get_pr_diff_rejects_diverged_and_behind_compare_status(self) -> None:
        for bad_status in ("diverged", "behind"):
            with self.subTest(status=bad_status):
                def handler(
                    args: list[str], stdin_text: str | None, *, _status: str = bad_status
                ) -> str:
                    if args == [
                        "gh",
                        "api",
                        f"repos/octo/repo/compare/{OLD_HEAD_SHA}...{HEAD_SHA}",
                    ]:
                        return json.dumps({"status": _status})
                    raise AssertionError(f"Unexpected fallback command: {args}")

                adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
                with self.assertRaises(SCMError) as ctx:
                    adapter.get_pr_diff("42", base_sha=OLD_HEAD_SHA, head_sha=HEAD_SHA)
                self.assertIn("not an ancestor", str(ctx.exception))
                self.assertEqual(len(runner.calls), 1)

    def test_list_pr_comments_paginates_and_normalizes_reactions(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args == ["gh", "api", "--paginate", "repos/octo/repo/issues/42/comments"]:
                page1 = json.dumps(
                    [
                        {
                            "id": 101,
                            "html_url": "https://github.com/octo/repo/pull/42#issuecomment-10",
                            "user": {"login": "csr-bot"},
                            "body": "Summary <!-- csr:state round=1 -->",
                            "created_at": "2026-12-24T01:00:00Z",
                            "reactions": {"total_count": 2},
                        }
                    ]
                )
                page2 = json.dumps(
                    [
                        {
                            "id": 102,
                            "user": {"login": "alice"},
                            "body": "dismiss F-001: intentional",
                            "created_at": "2026-12-24T02:00:00Z",
                            "reactions": {"total_count": 0},
                        }
                    ]
                )
                return f"{page1}\n{page2}"
            if args == [
                "gh",
                "api",
                "--paginate",
                "repos/octo/repo/issues/comments/101/reactions",
            ]:
                return json.dumps(
                    [
                        {"content": "+1", "user": {"login": "bob"}},
                        {"content": "THUMBS_DOWN", "user": {"login": "carol"}},
                    ]
                )
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        comments = adapter.list_pr_comments("42")
        self.assertEqual(len(comments), 2)
        self.assertEqual(comments[0].id, "101")
        self.assertEqual(
            comments[0].url, "https://github.com/octo/repo/pull/42#issuecomment-10"
        )
        self.assertEqual(comments[0].author_login, "csr-bot")
        self.assertEqual(
            [(r.content, r.user_login) for r in comments[0].reactions],
            [("+1", "bob"), ("-1", "carol")],
        )
        self.assertEqual(comments[1].id, "102")
        self.assertEqual(comments[1].reactions, [])
        # Zero-reaction comment skips the extra API call.
        reaction_calls = [c for c in runner.calls if "/reactions" in c[0][-1]]
        self.assertEqual(len(reaction_calls), 1)

    def test_list_review_threads_paginates_graphql_and_extracts_actor_reactions(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            self.assertEqual(args[:3], ["gh", "api", "graphql"])
            self.assertIn("owner=octo", args)
            self.assertIn("repo=repo", args)
            self.assertIn("number=42", args)
            if "cursor=CURSOR_1" not in args:
                return json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "pageInfo": {
                                            "hasNextPage": True,
                                            "endCursor": "CURSOR_1",
                                        },
                                        "nodes": [
                                            {
                                                "id": "PRRT_1",
                                                "isResolved": False,
                                                "isOutdated": False,
                                                "path": "src/app.py",
                                                "line": 20,
                                                "startLine": 18,
                                                "comments": {
                                                    "nodes": [
                                                        {
                                                            "id": "PRRC_1",
                                                            "url": "https://github.com/octo/repo/pull/42#discussion_r100",
                                                            "author": {"login": "csr-bot"},
                                                            "body": "Missing check",
                                                            "createdAt": "2026-12-24T01:00:00Z",
                                                            "reactions": {
                                                                "nodes": [
                                                                    {
                                                                        "content": "THUMBS_UP",
                                                                        "user": {"login": "alice"},
                                                                    },
                                                                    {
                                                                        "content": "THUMBS_DOWN",
                                                                        "user": {"login": "dave"},
                                                                    },
                                                                ]
                                                            },
                                                        }
                                                    ]
                                                },
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    }
                )
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {
                                        "hasNextPage": False,
                                        "endCursor": "CURSOR_2",
                                    },
                                    "nodes": [
                                        {
                                            "id": "PRRT_2",
                                            "isResolved": True,
                                            "isOutdated": True,
                                            "path": "src/old.py",
                                            "line": 5,
                                            "startLine": None,
                                            "comments": {
                                                "nodes": [
                                                    {
                                                        "id": "PRRC_2",
                                                        "author": None,
                                                        "body": "Resolved note",
                                                        "createdAt": "2026-12-24T03:00:00Z",
                                                        "reactions": {
                                                            "nodes": [
                                                                {
                                                                    "content": "HEART",
                                                                    "user": {"login": "eve"},
                                                                }
                                                            ]
                                                        },
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                }
                            }
                        }
                    }
                }
            )

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        threads = adapter.list_review_threads("42")
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(len(threads), 2)

        t1, t2 = threads
        self.assertEqual(t1.id, "PRRT_1")
        self.assertEqual(t1.path, "src/app.py")
        self.assertEqual(t1.line, 20)
        self.assertEqual(t1.start_line, 18)
        self.assertFalse(t1.is_resolved)
        self.assertFalse(t1.is_outdated)
        self.assertEqual(
            t1.comments[0].url,
            "https://github.com/octo/repo/pull/42#discussion_r100",
        )
        self.assertEqual(
            [(r.content, r.user_login) for r in t1.comments[0].reactions],
            [("+1", "alice"), ("-1", "dave")],
        )

        self.assertEqual(t2.id, "PRRT_2")
        self.assertTrue(t2.is_resolved)
        self.assertTrue(t2.is_outdated)
        self.assertIsNone(t2.start_line)
        self.assertEqual(t2.comments[0].author_login, "")
        self.assertEqual(
            [(r.content, r.user_login) for r in t2.comments[0].reactions],
            [("heart", "eve")],
        )

    def test_list_review_threads_raises_on_graphql_errors(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            return json.dumps({"errors": [{"message": "rate limit exceeded"}]})

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        with self.assertRaises(SCMError) as ctx:
            adapter.list_review_threads("42")
        self.assertIn("rate limit", str(ctx.exception))

    def test_list_review_threads_paginates_nested_comments_and_reactions(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            query_arg = next(a for a in args if a.startswith("query="))
            if "reviewThreads(" in query_arg:
                return json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                                        "nodes": [
                                            {
                                                "id": "PRRT_1",
                                                "isResolved": False,
                                                "isOutdated": False,
                                                "path": "src/app.py",
                                                "line": 10,
                                                "startLine": 8,
                                                "comments": {
                                                    "pageInfo": {
                                                        "hasNextPage": True,
                                                        "endCursor": "C_CUR_1",
                                                    },
                                                    "nodes": [
                                                        {
                                                            "id": "PRRC_1",
                                                            "author": {"login": "csr-bot"},
                                                            "body": "Root finding",
                                                            "createdAt": "2026-12-24T01:00:00Z",
                                                            "reactions": {
                                                                "pageInfo": {
                                                                    "hasNextPage": True,
                                                                    "endCursor": "R_CUR_1",
                                                                },
                                                                "nodes": [
                                                                    {
                                                                        "content": "THUMBS_UP",
                                                                        "user": {"login": "u1"},
                                                                    }
                                                                ],
                                                            },
                                                        }
                                                    ],
                                                },
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    }
                )
            if "PullRequestReviewComment" in query_arg:
                if "id=PRRC_1" in args and "cursor=R_CUR_1" in args:
                    return json.dumps(
                        {
                            "data": {
                                "node": {
                                    "reactions": {
                                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                                        "nodes": [
                                            {"content": "THUMBS_DOWN", "user": {"login": "u2"}}
                                        ],
                                    }
                                }
                            }
                        }
                    )
                if "id=PRRC_2" in args and "cursor=R_CUR_2" in args:
                    return json.dumps(
                        {
                            "data": {
                                "node": {
                                    "reactions": {
                                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                                        "nodes": [
                                            {"content": "EYES", "user": {"login": "u4"}}
                                        ],
                                    }
                                }
                            }
                        }
                    )
            if "PullRequestReviewThread" in query_arg:
                self.assertIn("id=PRRT_1", args)
                self.assertIn("cursor=C_CUR_1", args)
                return json.dumps(
                    {
                        "data": {
                            "node": {
                                "comments": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "id": "PRRC_2",
                                            "url": "https://github.com/octo/repo/pull/42#discussion_r2",
                                            "author": {"login": "alice"},
                                            "body": "dismiss F-001: intentional",
                                            "createdAt": "2026-12-24T02:00:00Z",
                                            "reactions": {
                                                "pageInfo": {
                                                    "hasNextPage": True,
                                                    "endCursor": "R_CUR_2",
                                                },
                                                "nodes": [
                                                    {"content": "HEART", "user": {"login": "u3"}}
                                                ],
                                            },
                                        },
                                        {
                                            "id": "PRRC_3",
                                            "author": {"login": "bob"},
                                            "body": "follow-up without url",
                                            "createdAt": "2026-12-24T02:30:00Z",
                                            "reactions": {
                                                "pageInfo": {
                                                    "hasNextPage": False,
                                                    "endCursor": None,
                                                },
                                                "nodes": [],
                                            },
                                        },
                                    ],
                                }
                            }
                        }
                    }
                )
            raise AssertionError(f"Unexpected GraphQL call: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        threads = adapter.list_review_threads("42")
        self.assertEqual(len(runner.calls), 4)
        self.assertEqual(len(threads), 1)
        self.assertEqual([c.id for c in threads[0].comments], ["PRRC_1", "PRRC_2", "PRRC_3"])
        self.assertEqual(
            threads[0].comments[1].url,
            "https://github.com/octo/repo/pull/42#discussion_r2",
        )
        self.assertIsNone(threads[0].comments[2].url)
        self.assertEqual(
            [(r.content, r.user_login) for r in threads[0].comments[0].reactions],
            [("+1", "u1"), ("-1", "u2")],
        )
        self.assertEqual(
            [(r.content, r.user_login) for r in threads[0].comments[1].reactions],
            [("heart", "u3"), ("eyes", "u4")],
        )

        # Repeated nested cursor must raise SCMError rather than looping forever.
        def loop_handler(args: list[str], stdin_text: str | None) -> str:
            query_arg = next(a for a in args if a.startswith("query="))
            if "reviewThreads(" in query_arg:
                return json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "pageInfo": {"hasNextPage": False},
                                        "nodes": [
                                            {
                                                "id": "PRRT_LOOP",
                                                "path": "src/a.py",
                                                "line": 1,
                                                "comments": {
                                                    "pageInfo": {"hasNextPage": True, "endCursor": "SAME"},
                                                    "nodes": [],
                                                },
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    }
                )
            return json.dumps(
                {
                    "data": {
                        "node": {
                            "comments": {
                                "pageInfo": {"hasNextPage": True, "endCursor": "SAME"},
                                "nodes": [],
                            }
                        }
                    }
                }
            )

        loop_adapter, _ = self._make_adapter(loop_handler, options={"repo": "octo/repo"})
        with self.assertRaises(SCMError) as ctx:
            loop_adapter.list_review_threads("42")
        self.assertIn("cursor", str(ctx.exception).lower())

    def test_post_pr_comment_creates_and_updates_existing_comment_id(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args == [
                "gh",
                "api",
                "-X",
                "POST",
                "repos/octo/repo/issues/42/comments",
                "--input",
                "-",
            ]:
                self.assertEqual(json.loads(stdin_text or ""), {"body": "Round 1"})
                return json.dumps({"id": 5001})
            if args == [
                "gh",
                "api",
                "-X",
                "PATCH",
                "repos/octo/repo/issues/comments/5001",
                "--input",
                "-",
            ]:
                self.assertEqual(json.loads(stdin_text or ""), {"body": "Round 2"})
                return json.dumps({"id": 5001})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        cid = adapter.post_pr_comment("42", "Round 1")
        self.assertEqual(cid, "5001")
        updated_cid = adapter.post_pr_comment("42", "Round 2", existing_comment_id="5001")
        self.assertEqual(updated_cid, "5001")
        self.assertEqual(len(runner.calls), 2)

    def test_post_inline_comments_posts_review_with_line_range(self) -> None:
        captured: dict[str, Any] = {}

        def handler(args: list[str], stdin_text: str | None) -> str:
            self.assertEqual(
                args,
                [
                    "gh",
                    "api",
                    "-X",
                    "POST",
                    "repos/octo/repo/pulls/42/reviews",
                    "--input",
                    "-",
                ],
            )
            captured["payload"] = json.loads(stdin_text or "")
            return json.dumps({"id": 9001})

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        self.assertEqual(adapter.post_inline_comments("42", HEAD_SHA, []), [])
        self.assertEqual(runner.calls, [])

        ids = adapter.post_inline_comments(
            "42",
            HEAD_SHA,
            [
                InlineComment(
                    path="src/app.py",
                    line=15,
                    start_line=12,
                    body="Range issue",
                ),
                InlineComment(
                    path="src/lib.py",
                    line=8,
                    start_line=8,
                    body="Single line issue",
                ),
            ],
        )
        self.assertEqual(ids, ["9001"])
        self.assertEqual(
            captured["payload"],
            {
                "commit_id": HEAD_SHA,
                "event": "COMMENT",
                "comments": [
                    {
                        "path": "src/app.py",
                        "line": 15,
                        "start_line": 12,
                        "side": "RIGHT",
                        "body": "Range issue",
                    },
                    {
                        "path": "src/lib.py",
                        "line": 8,
                        "side": "RIGHT",
                        "body": "Single line issue",
                    },
                ],
            },
        )

    def test_approve_pr_submits_approve_event(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            self.assertEqual(
                args,
                [
                    "gh",
                    "api",
                    "-X",
                    "POST",
                    "repos/octo/repo/pulls/42/reviews",
                    "--input",
                    "-",
                ],
            )
            self.assertEqual(
                json.loads(stdin_text or ""),
                {
                    "commit_id": HEAD_SHA,
                    "event": "APPROVE",
                    "body": "5/5 Production ready",
                },
            )
            return json.dumps({"id": 9002})

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        adapter.approve_pr("42", HEAD_SHA, "5/5 Production ready")

    def test_list_merged_prs_filters_target_branch_and_iso_window(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "pr", "list"]:
                self.assertIn("merged", args)
                self.assertIn("main", args)
                self.assertIn("--search", args)
                search_idx = args.index("--search")
                self.assertEqual(
                    args[search_idx + 1],
                    "is:merged base:main merged:2026-12-24T00:00:00Z..2026-12-24T23:59:59Z",
                )
                self.assertIn("200", args)
                self.assertIn("--repo", args)
                self.assertIn("octo/repo", args)
                return json.dumps(
                    [
                        {
                            "number": 10,
                            "id": "PR_10",
                            "title": "In window UTC",
                            "body": "",
                            "url": "https://github.com/octo/repo/pull/10",
                            "state": "MERGED",
                            "isDraft": False,
                            "author": {"login": "alice"},
                            "baseRefName": "main",
                            "headRefName": "fix/10",
                            "mergeCommit": {"oid": MERGE_SHA},
                            "mergedAt": "2026-12-24T00:00:00Z",
                        },
                        {
                            "number": 11,
                            "id": "PR_11",
                            "title": "In window offset",
                            "body": "",
                            "url": "https://github.com/octo/repo/pull/11",
                            "state": "MERGED",
                            "isDraft": False,
                            "author": {"login": "bob"},
                            "baseRefName": "main",
                            "headRefName": "fix/11",
                            "mergeCommit": {"oid": MERGE_SHA},
                            "mergedAt": "2026-12-25T07:59:59+08:00",
                        },
                        {
                            "number": 12,
                            "id": "PR_12",
                            "title": "Wrong branch",
                            "body": "",
                            "url": "https://github.com/octo/repo/pull/12",
                            "state": "MERGED",
                            "isDraft": False,
                            "author": {"login": "carol"},
                            "baseRefName": "release",
                            "headRefName": "fix/12",
                            "mergeCommit": {"oid": MERGE_SHA},
                            "mergedAt": "2026-12-24T12:00:00Z",
                        },
                        {
                            "number": 13,
                            "id": "PR_13",
                            "title": "Before window",
                            "body": "",
                            "url": "https://github.com/octo/repo/pull/13",
                            "state": "MERGED",
                            "isDraft": False,
                            "author": {"login": "dave"},
                            "baseRefName": "main",
                            "headRefName": "fix/13",
                            "mergeCommit": {"oid": MERGE_SHA},
                            "mergedAt": "2026-12-23T23:59:59Z",
                        },
                    ]
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/10"]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            if args == ["gh", "api", "repos/octo/repo/pulls/11"]:
                return json.dumps({"base": {"sha": OLD_HEAD_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        prs = adapter.list_merged_prs(
            "main", "2026-12-24T00:00:00Z", "2026-12-24T23:59:59Z"
        )
        self.assertEqual([pr.number for pr in prs], [10, 11])
        self.assertEqual(prs[0].base_sha, BASE_SHA)
        self.assertEqual(prs[0].head_sha, HEAD_SHA)
        self.assertEqual(prs[1].base_sha, OLD_HEAD_SHA)
        # Only matched PRs trigger REST enrichment.
        self.assertEqual(len([c for c in runner.calls if "/pulls/" in c[0][-1]]), 2)

    def test_gh_failure_raises_scm_error(self) -> None:
        adapter_cmd_err, _ = self._make_adapter(
            lambda args, stdin: subprocess.CalledProcessError(1, args, stderr="HTTP 502"),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            adapter_cmd_err.get_pr("42")

        adapter_os_err, _ = self._make_adapter(
            lambda args, stdin: FileNotFoundError("gh not found"),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            adapter_os_err.get_pr_diff("42")

        adapter_bad_json, _ = self._make_adapter(
            lambda args, stdin: "not-json{",
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            adapter_bad_json.list_pr_comments("42")

    def test_invalid_refs_and_shas_are_rejected(self) -> None:
        adapter, runner = self._make_adapter(
            lambda args, stdin: "", options={"repo": "octo/repo"}
        )
        for bad_pr in ["", "-1", "--help", "0", "42/../1", "abc", "42 "]:
            with self.subTest(bad_pr=bad_pr), self.assertRaises(ValueError):
                adapter.get_pr(bad_pr)
        for bad_sha in ["", "-p", "--stat", "abc", "g" * 40, f"{BASE_SHA}..{HEAD_SHA}"]:
            with self.subTest(bad_sha=bad_sha), self.assertRaises(ValueError):
                adapter.approve_pr("42", bad_sha, "ok")
        for bad_repo in ["", "-bad/repo", "owner/-repo", "owner/../repo", "noslash"]:
            with self.subTest(bad_repo=bad_repo), self.assertRaises(ValueError):
                GitHubAdapter(repo_root=".", options={"repo": bad_repo}, runner=runner)
        with self.assertRaises(ValueError):
            adapter.post_pr_comment("42", "hi", existing_comment_id="../999")
        with self.assertRaises(ValueError):
            adapter.list_merged_prs("--all", "2026-12-24T00:00:00Z", "2026-12-24T23:59:59Z")
        with self.assertRaises(ValueError):
            adapter.list_merged_prs("main", "2026-12-25T00:00:00Z", "2026-12-24T00:00:00Z")
        self.assertEqual(runner.calls, [])

    def test_default_runner_replaces_invalid_utf8_and_run_wraps_decode_error(self) -> None:
        default_adapter = GitHubAdapter(repo_root=".", options={"repo": "octo/repo"})
        out = default_adapter._default_runner(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'diff \\xff\\xfe ok\\n')",
            ]
        )
        self.assertIn("diff ", out)
        self.assertIn("\ufffd", out)
        self.assertIn(" ok\n", out)

        decode_adapter, _ = self._make_adapter(
            lambda args, stdin: UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError) as ctx:
            decode_adapter.get_pr_diff("42")
        self.assertIn("decode", str(ctx.exception).lower())

    def test_default_runner_routes_git_commands_through_core_git_ops(self) -> None:
        default_adapter = GitHubAdapter(repo_root="/tmp/repo", options={"repo": "octo/repo"})
        ok_proc = subprocess.CompletedProcess(
            args=["git", "-C", "/tmp/repo", "fetch", "--no-tags", "origin", OLD_HEAD_SHA],
            returncode=0,
            stdout="",
            stderr="",
        )
        with (
            mock.patch("core.scm.github.run_git", return_value=ok_proc) as mock_run_git,
            mock.patch("core.scm.github.subprocess.run") as mock_subprocess_run,
        ):
            self.assertTrue(default_adapter.fetch_commit("/tmp/repo", OLD_HEAD_SHA))
        mock_run_git.assert_called_once_with(
            "/tmp/repo",
            ["fetch", "--no-tags", "origin", OLD_HEAD_SHA],
            errors="replace",
            input_text=None,
        )
        mock_subprocess_run.assert_not_called()

    def test_trailing_newlines_rejected_by_all_validators(self) -> None:
        adapter, runner = self._make_adapter(
            lambda args, stdin: "", options={"repo": "octo/repo"}
        )
        with self.assertRaises(ValueError):
            adapter.get_pr("42\n")
        with self.assertRaises(ValueError):
            adapter.get_pr("https://github.com/octo/repo/pull/42\n")
        with self.assertRaises(ValueError):
            adapter.approve_pr("42", f"{HEAD_SHA}\n", "ok")
        with self.assertRaises(ValueError):
            adapter.post_pr_comment("42", "hi", existing_comment_id="101\n")
        with self.assertRaises(ValueError):
            adapter.add_comment_reaction("42", "901\n", "+1")
        with self.assertRaises(ValueError):
            adapter.add_comment_reaction("42", "PRRC_kwDO123\n", "+1")
        with self.assertRaises(ValueError):
            adapter.reply_review_thread("42", "PRRT_kwDO123\n", "fixed")
        with self.assertRaises(ValueError):
            adapter.resolve_review_thread("42", "PRRT_kwDO123\n")
        with self.assertRaises(ValueError):
            GitHubAdapter(repo_root=".", options={"repo": "octo/repo\n"}, runner=runner)
        self.assertEqual(runner.calls, [])

    def test_list_review_threads_falls_back_to_original_line_for_outdated_threads(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            query_arg = next(a for a in args if a.startswith("query="))
            self.assertIn("originalLine", query_arg)
            self.assertIn("originalStartLine", query_arg)
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [
                                        {
                                            "id": "PRRT_OUTDATED",
                                            "isResolved": False,
                                            "isOutdated": True,
                                            "path": "src/fixed.py",
                                            "line": None,
                                            "startLine": None,
                                            "originalLine": 42,
                                            "originalStartLine": 38,
                                            "comments": {"nodes": []},
                                        },
                                        {
                                            "id": "PRRT_ACTIVE",
                                            "isResolved": False,
                                            "isOutdated": False,
                                            "path": "src/live.py",
                                            "line": 15,
                                            "startLine": None,
                                            "originalLine": 12,
                                            "originalStartLine": 10,
                                            "comments": {"nodes": []},
                                        },
                                    ],
                                }
                            }
                        }
                    }
                }
            )

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        threads = adapter.list_review_threads("42")
        self.assertEqual(len(threads), 2)
        self.assertEqual(threads[0].line, 42)
        self.assertEqual(threads[0].start_line, 38)
        # Active threads keep their live line/startLine without mixing originalStartLine.
        self.assertEqual(threads[1].line, 15)
        self.assertIsNone(threads[1].start_line)

    def test_review_threads_query_stays_within_github_graphql_node_limit(self) -> None:
        import re

        from core.scm.github import _REVIEW_THREADS_QUERY

        threads_match = re.search(r"reviewThreads\(\s*first:\s*(\d+)", _REVIEW_THREADS_QUERY)
        comments_match = re.search(r"comments\(\s*first:\s*(\d+)", _REVIEW_THREADS_QUERY)
        reactions_match = re.search(r"reactions\(\s*first:\s*(\d+)", _REVIEW_THREADS_QUERY)
        self.assertIsNotNone(threads_match)
        self.assertIsNotNone(comments_match)
        self.assertIsNotNone(reactions_match)
        t = int(threads_match.group(1))
        c = int(comments_match.group(1))
        r = int(reactions_match.group(1))
        max_possible_nodes = t + (t * c) + (t * c * r)
        self.assertLessEqual(max_possible_nodes, 500_000)

    def test_build_pr_info_handles_null_is_draft_rest_merged_state_and_missing_number(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:4] == ["gh", "pr", "view", "50"]:
                return json.dumps(
                    {
                        "number": 50,
                        "id": "PR_50",
                        "title": "Draft PR",
                        "body": "",
                        "url": "https://github.com/octo/repo/pull/50",
                        "state": "OPEN",
                        "isDraft": None,
                        "author": {"login": "alice"},
                        "baseRefName": "main",
                        "headRefName": "feat/draft",
                    }
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/50"]:
                return json.dumps(
                    {
                        "draft": True,
                        "base": {"sha": BASE_SHA},
                        "head": {"sha": HEAD_SHA},
                    }
                )
            if args[:4] == ["gh", "pr", "view", "51"]:
                return json.dumps({"number": 51, "id": "PR_51", "title": "Merged REST fallback"})
            if args == ["gh", "api", "repos/octo/repo/pulls/51"]:
                return json.dumps(
                    {
                        "state": "closed",
                        "merged_at": "2026-12-24T12:00:00Z",
                        "merge_commit_sha": MERGE_SHA,
                        "base": {"sha": BASE_SHA, "ref": "main"},
                        "head": {"sha": HEAD_SHA, "ref": "feat/merged"},
                    }
                )
            if args[:4] == ["gh", "pr", "view", "52"]:
                return json.dumps({"id": "PR_52", "title": "No number"})
            if args == ["gh", "api", "repos/octo/repo/pulls/52"]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        draft_pr = adapter.get_pr("50")
        self.assertTrue(draft_pr.is_draft)

        merged_pr = adapter.get_pr("51")
        self.assertEqual(merged_pr.state, "MERGED")
        self.assertEqual(merged_pr.merge_commit_sha, MERGE_SHA)

        with self.assertRaises(SCMError):
            adapter.get_pr("52")

    def test_post_inline_comments_left_start_side_validation_and_id_fallback(self) -> None:
        captured: dict[str, Any] = {}

        def handler(args: list[str], stdin_text: str | None) -> str:
            captured["payload"] = json.loads(stdin_text or "")
            # Response has a non-empty comments array lacking "id", but review has "id".
            return json.dumps({"id": 9099, "comments": [{"body": "echo"}]})

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        with self.assertRaises(ValueError):
            adapter.post_inline_comments(
                "42", HEAD_SHA, [InlineComment(path="a.py", line=True, body="bad")]  # type: ignore[arg-type]
            )
        with self.assertRaises(ValueError):
            adapter.post_inline_comments(
                "42", HEAD_SHA, [InlineComment(path="", line=1, body="bad")]
            )
        self.assertEqual(runner.calls, [])

        ids = adapter.post_inline_comments(
            "42",
            HEAD_SHA,
            [
                InlineComment(
                    path="src/old.py",
                    line=20,
                    start_line=15,
                    side="LEFT",
                    body="Deleted block issue",
                )
            ],
        )
        self.assertEqual(ids, ["9099"])
        self.assertEqual(
            captured["payload"]["comments"],
            [
                {
                    "path": "src/old.py",
                    "line": 20,
                    "start_line": 15,
                    "side": "LEFT",
                    "start_side": "LEFT",
                    "body": "Deleted block issue",
                }
            ],
        )

    def test_malformed_external_responses_raise_scm_error_and_branch_iso_edge_cases(self) -> None:
        # 1. list_pr_comments missing comment id -> SCMError (not ValueError)
        bad_comment_adapter, _ = self._make_adapter(
            lambda args, stdin: json.dumps([{"body": "missing id"}]),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            bad_comment_adapter.list_pr_comments("42")

        # 2. list_review_threads non-dict data -> SCMError (not AttributeError)
        bad_gql_adapter, _ = self._make_adapter(
            lambda args, stdin: json.dumps({"data": ["unexpected"]}),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            bad_gql_adapter.list_review_threads("42")

        # 3. list_merged_prs malformed mergedAt / missing number -> SCMError
        bad_merged_adapter, _ = self._make_adapter(
            lambda args, stdin: json.dumps(
                [{"state": "MERGED", "baseRefName": "main", "mergedAt": "not-a-date"}]
            ),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            bad_merged_adapter.list_merged_prs(
                "main", "2026-12-24T00:00:00z", "2026-12-24T23:59:59z"
            )

        missing_num_adapter, _ = self._make_adapter(
            lambda args, stdin: json.dumps(
                [{"state": "MERGED", "baseRefName": "main", "mergedAt": "2026-12-24T12:00:00Z"}]
            ),
            options={"repo": "octo/repo"},
        )
        with self.assertRaises(SCMError):
            missing_num_adapter.list_merged_prs(
                "main", "2026-12-24T00:00:00Z", "2026-12-24T23:59:59Z"
            )

        # 4. get_pr_diff falls back to local git even if compare API error mentions "not an ancestor"
        def compare_err_handler(args: list[str], stdin_text: str | None) -> str:
            if args[:2] == ["gh", "api"]:
                raise SCMError("HTTP 502: transient proxy error (not an ancestor check)")
            if args[:4] == ["git", "-C", "/tmp/repo", "merge-base"]:
                return ""
            if args[:4] == ["git", "-C", "/tmp/repo", "diff"]:
                return "diff --git a/x.py b/x.py\n+ok\n"
            raise AssertionError(f"Unexpected command: {args}")

        fallback_adapter, _ = self._make_adapter(
            compare_err_handler, options={"repo": "octo/repo"}
        )
        self.assertIn("x.py", fallback_adapter.get_pr_diff("42", OLD_HEAD_SHA, HEAD_SHA))

        # 5. Branch names with git-illegal/search-breaking chars rejected
        for bad_branch in ["main:foo", 'main"bar', "main\x7f", "a//b", "/main", "main/", "main@{0}"]:
            with self.subTest(bad_branch=bad_branch), self.assertRaises(ValueError):
                bad_comment_adapter.list_merged_prs(
                    bad_branch, "2026-12-24T00:00:00Z", "2026-12-24T23:59:59Z"
                )

    def test_e2e_pr_url_edge_cases_query_fragment_tabs_enterprise_and_fork_mismatch(
        self,
    ) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:4] == ["gh", "pr", "view", "42"]:
                return json.dumps(
                    {
                        "number": 42,
                        "id": "PR_42",
                        "title": "URL Edge Case",
                        "body": "",
                        "url": "https://github.com/octo/repo/pull/42",
                        "state": "OPEN",
                        "isDraft": False,
                        "author": {"login": "alice"},
                        "baseRefName": "main",
                        "headRefName": "feat",
                    }
                )
            if args == ["gh", "api", "repos/octo/repo/pulls/42"]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        for valid_url in [
            "https://github.com/octo/repo/pull/42/",
            "https://github.com/octo/repo/pull/42?w=1",
            "https://github.com/octo/repo/pull/42#issuecomment-999",
            "https://github.com/octo/repo/pull/42/files",
            "https://github.com/octo/repo/pull/42/files?w=1#diff-abc123",
            "https://github.com/octo/repo/pull/42/commits",
            "https://github.com/octo/repo/pull/42/checks",
            "https://git.enterprise.internal:8443/octo/repo/pull/42/files/",
        ]:
            with self.subTest(valid_url=valid_url):
                pr = adapter.get_pr(valid_url)
                self.assertEqual(pr.number, 42)

        # Fork / wrong repo URLs with query/tabs still raise SCMError
        for wrong_repo_url in [
            "https://github.com/fork-owner/repo/pull/42/files?w=1",
            "https://git.enterprise.internal/other/repo/pull/42#discussion_r1",
        ]:
            with self.subTest(wrong_repo_url=wrong_repo_url), self.assertRaises(SCMError):
                adapter.get_pr(wrong_repo_url)

        # Malicious or unsupported URL paths/control chars raise ValueError
        for bad_url in [
            "http://github.com/octo/repo/pull/42",
            "https://github.com/octo/repo/pull/42/../43",
            "https://github.com/octo/repo/pull/42/evil",
            "https://github.com/octo/repo/pull/42?w=1\n",
            "https://github.com/octo/repo/pull/42#frag with space",
        ]:
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                adapter.get_pr(bad_url)

    def test_e2e_list_merged_prs_bisects_when_hitting_200_cap_and_handles_tz_boundaries(
        self,
    ) -> None:
        # Simulate 260 PRs merged across 2026-12-24 UTC (130 in morning, 130 in afternoon).
        # Also include 1 PR 1s before and 1 PR 1s after the +08:00 day window.
        all_prs: list[dict[str, Any]] = []
        for idx in range(260):
            hour = 2 + (idx // 20)  # 02:00..14:59 UTC (20 per hour -> 260 total)
            minute = idx % 20
            all_prs.append(
                {
                    "number": 1000 + idx,
                    "id": f"PR_{1000 + idx}",
                    "title": f"PR {idx}",
                    "body": "",
                    "url": f"https://github.com/octo/repo/pull/{1000 + idx}",
                    "state": "MERGED",
                    "isDraft": False,
                    "author": {"login": "dev"},
                    "baseRefName": "main",
                    "headRefName": f"feat/{idx}",
                    "mergeCommit": {"oid": MERGE_SHA},
                    "mergedAt": f"2026-12-24T{hour:02d}:{minute:02d}:00Z",
                }
            )
        # Boundary PRs relative to 2026-12-24T00:00:00Z..2026-12-24T23:59:59Z
        all_prs.append(
            {
                "number": 999,
                "id": "PR_999",
                "title": "Just before",
                "body": "",
                "url": "https://github.com/octo/repo/pull/999",
                "state": "MERGED",
                "isDraft": False,
                "author": {"login": "dev"},
                "baseRefName": "main",
                "headRefName": "before",
                "mergeCommit": {"oid": MERGE_SHA},
                "mergedAt": "2026-12-23T23:59:59Z",
            }
        )

        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "pr", "list"]:
                search_arg = args[args.index("--search") + 1]
                range_token = next(t for t in search_arg.split() if t.startswith("merged:"))
                lo, hi = range_token.removeprefix("merged:").split("..", 1)
                limit = int(args[args.index("--limit") + 1])
                matched = [p for p in all_prs if lo <= p["mergedAt"] <= hi]
                return json.dumps(matched[:limit])
            if args[:2] == ["gh", "api"] and "/pulls/" in args[2]:
                return json.dumps({"base": {"sha": BASE_SHA}, "head": {"sha": HEAD_SHA}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        prs = adapter.list_merged_prs(
            "main", "2026-12-24T00:00:00Z", "2026-12-24T23:59:59Z"
        )
        self.assertEqual(len(prs), 260)
        self.assertEqual({p.number for p in prs}, set(range(1000, 1260)))
        list_calls = [c for c in runner.calls if c[0][:3] == ["gh", "pr", "list"]]
        self.assertGreaterEqual(len(list_calls), 3)

        # Timezone offset day-boundary check (+08:00):
        # 2026-12-24T10:00:00+08:00 == 2026-12-24T02:00:00Z (inclusive)
        # 2026-12-24T10:59:59+08:00 == 2026-12-24T02:59:59Z (inclusive)
        tz_prs = adapter.list_merged_prs(
            "main", "2026-12-24T10:00:00+08:00", "2026-12-24T10:59:59+08:00"
        )
        self.assertEqual(len(tz_prs), 20)
        self.assertEqual({p.number for p in tz_prs}, set(range(1000, 1020)))

    def test_e2e_real_git_repo_fallback_diff_non_utf8_and_rebased_divergence(self) -> None:
        def _git(repo: Path, *git_args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo), *git_args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            ).stdout.strip()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            bare = tmp_p / "origin.git"
            subprocess.run(
                ["git", "init", "--bare", "-b", "main", str(bare)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            seed = tmp_p / "seed"
            subprocess.run(
                ["git", "clone", str(bare), str(seed)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            _git(seed, "config", "user.name", "Test")
            _git(seed, "config", "user.email", "test@example.com")
            (seed / "latin1.txt").write_bytes(b"header\nval = caf\xe9\n")
            _git(seed, "add", "latin1.txt")
            _git(seed, "commit", "-m", "base")
            _git(seed, "push", "origin", "main")
            base_sha = _git(seed, "rev-parse", "HEAD")

            # Linear PR commit with non-UTF-8 content
            _git(seed, "checkout", "-b", "pr-linear")
            (seed / "latin1.txt").write_bytes(b"header\nval = caf\xe9 \xff\xfe\n")
            _git(seed, "add", "latin1.txt")
            _git(seed, "commit", "-m", "non-utf8 change")
            linear_head = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "origin", "HEAD:refs/pull/42/head")

            # Diverged/rebased commit on separate branch
            _git(seed, "checkout", "main")
            _git(seed, "checkout", "-b", "pr-rebased")
            (seed / "other.txt").write_text("rebased\n", encoding="utf-8")
            _git(seed, "add", "other.txt")
            _git(seed, "commit", "-m", "rebased")
            rebased_head = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "origin", "HEAD:refs/pull/43/head")

            local = tmp_p / "local"
            subprocess.run(
                ["git", "clone", str(bare), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )

            real_adapter = GitHubAdapter(repo_root=str(local), options={"repo": "octo/repo"})

            def gh_compare_fails_git_real(args: list[str], stdin_text: str | None) -> str:
                if args[0] == "gh":
                    raise SCMError("HTTP 406: diff exceeds limit")
                return real_adapter._default_runner(args, stdin_text)

            adapter = GitHubAdapter(
                repo_root=str(local),
                options={"repo": "octo/repo"},
                runner=gh_compare_fails_git_real,
            )

            fetched_42 = adapter.fetch_pr_head("42", str(local))
            self.assertEqual(fetched_42, linear_head)
            fetched_43 = adapter.fetch_pr_head("43", str(local))
            self.assertEqual(fetched_43, rebased_head)

            # Linear base -> head falls back to real git diff and decodes invalid UTF-8 cleanly.
            diff = adapter.get_pr_diff("42", base_sha=base_sha, head_sha=linear_head)
            self.assertIn("diff --git a/latin1.txt b/latin1.txt", diff)
            self.assertIn("\ufffd", diff)

            # Diverged linear_head -> rebased_head fails real git merge-base --is-ancestor!
            with self.assertRaises(SCMError):
                adapter.get_pr_diff("43", base_sha=linear_head, head_sha=rebased_head)

    def test_add_comment_reaction_graphql_and_rest_routing(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "api", "graphql"]:
                self.assertIn("addReaction", " ".join(args))
                return json.dumps({"data": {"addReaction": {"reaction": {"content": "THUMBS_UP"}}}})
            if (
                args[:5]
                == ["gh", "api", "-X", "POST", "repos/octo/repo/pulls/comments/901/reactions"]
            ):
                self.assertEqual(json.loads(stdin_text or "{}"), {"content": "+1"})
                return json.dumps({"id": 1, "content": "+1"})
            if (
                args[:5]
                == ["gh", "api", "-X", "POST", "repos/octo/repo/issues/comments/902/reactions"]
            ):
                self.assertEqual(json.loads(stdin_text or "{}"), {"content": "-1"})
                return json.dumps({"id": 2, "content": "-1"})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, runner = self._make_adapter(handler, options={"repo": "octo/repo"})
        # GraphQL Node ID (from list_review_threads) -> GraphQL addReaction mutation
        adapter.add_comment_reaction("42", "PRRC_kwDO12345", "thumbs_up", is_review_comment=True)
        adapter.add_comment_reaction(
            "https://github.com/octo/repo/pull/42", "PRRC_kwDO12345", "-1", is_review_comment=True
        )
        # Numeric REST IDs -> pull review comment vs issue comment reaction endpoints
        adapter.add_comment_reaction("42", "901", "+1", is_review_comment=True)
        adapter.add_comment_reaction("42", "902", "thumbs_down", is_review_comment=False)

        self.assertEqual(len(runner.calls), 4)
        self.assertIn("subjectId=PRRC_kwDO12345", runner.calls[0][0])
        self.assertIn("content=THUMBS_UP", runner.calls[0][0])
        self.assertIn("content=THUMBS_DOWN", runner.calls[1][0])

    def test_add_comment_reaction_validation_and_cross_repo_url_rejection(self) -> None:
        adapter, _ = self._make_adapter(
            lambda args, stdin: "{}", options={"repo": "octo/repo"}
        )
        with self.assertRaises(ValueError):
            adapter.add_comment_reaction("42", "PRRC_kwDO123", "rocket")
        with self.assertRaises(ValueError):
            adapter.add_comment_reaction("42", "", "+1")
        with self.assertRaises(ValueError):
            adapter.add_comment_reaction("42", "bad id with spaces", "+1")
        with self.assertRaises(SCMError):
            adapter.add_comment_reaction(
                "https://github.com/other/repo/pull/42", "PRRC_kwDO123", "+1"
            )

    def test_reply_review_thread_success_and_error_cases(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "api", "graphql"]:
                if "threadId=PRRT_missing" in args:
                    return json.dumps({"data": {"addPullRequestReviewThreadReply": {}}})
                self.assertIn("addPullRequestReviewThreadReply", " ".join(args))
                self.assertIn("threadId=PRRT_kwDO777", args)
                self.assertIn("body=已修复空值判断", args)
                return json.dumps(
                    {
                        "data": {
                            "addPullRequestReviewThreadReply": {
                                "comment": {"id": "PRRC_kwDO999"}
                            }
                        }
                    }
                )
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        reply_id = adapter.reply_review_thread("42", "PRRT_kwDO777", "已修复空值判断")
        self.assertEqual(reply_id, "PRRC_kwDO999")

        with self.assertRaises(ValueError):
            adapter.reply_review_thread("42", "PRRT_kwDO777", "   ")
        with self.assertRaises(SCMError):
            adapter.reply_review_thread("42", "PRRT_missing", "Fixed")
        with self.assertRaises(SCMError):
            adapter.reply_review_thread(
                "https://github.com/other/repo/pull/42", "PRRT_kwDO777", "Fixed"
            )

    def test_resolve_review_thread_success_and_failure_modes(self) -> None:
        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "api", "graphql"]:
                self.assertIn("resolveReviewThread", " ".join(args))
                if "threadId=PRRT_ok" in args:
                    return json.dumps(
                        {
                            "data": {
                                "resolveReviewThread": {
                                    "thread": {"id": "PRRT_ok", "isResolved": True}
                                }
                            }
                        }
                    )
                if "threadId=PRRT_false" in args:
                    return json.dumps(
                        {
                            "data": {
                                "resolveReviewThread": {
                                    "thread": {"id": "PRRT_false", "isResolved": False}
                                }
                            }
                        }
                    )
                return json.dumps({"errors": [{"message": "forbidden"}]})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        adapter.resolve_review_thread("https://github.com/octo/repo/pull/42", "PRRT_ok")

        with self.assertRaises(SCMError):
            adapter.resolve_review_thread("42", "PRRT_false")
        with self.assertRaises(SCMError):
            adapter.resolve_review_thread("42", "PRRT_err")
        with self.assertRaises(ValueError):
            adapter.resolve_review_thread("42", "bad thread id")
        with self.assertRaises(SCMError):
            adapter.resolve_review_thread(
                "https://github.com/other/repo/pull/42", "PRRT_ok"
            )

    def test_add_comment_reaction_accepts_legacy_base64_node_id_with_plus_and_slash(self) -> None:
        legacy_node_id = "MDI0OlB1bGxS+ZXF1ZXN0/123=="

        def handler(args: list[str], stdin_text: str | None) -> str:
            if args[:3] == ["gh", "api", "graphql"]:
                self.assertIn(f"subjectId={legacy_node_id}", args)
                return json.dumps({"data": {"addReaction": {"reaction": {"content": "THUMBS_UP"}}}})
            raise AssertionError(f"Unexpected command: {args}")

        adapter, _ = self._make_adapter(handler, options={"repo": "octo/repo"})
        adapter.add_comment_reaction("42", legacy_node_id, "+1")


if __name__ == "__main__":
    unittest.main()
