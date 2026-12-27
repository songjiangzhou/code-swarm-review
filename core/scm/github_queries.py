"""GitHub GraphQL query/mutation documents and pure validation/parsing helpers."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from core.scm.base import SCMError

PR_VIEW_FIELDS = (
    "number,id,title,body,url,state,isDraft,author,"
    "baseRefName,headRefName,baseRefOid,headRefOid,mergeCommit,mergedAt"
)

PR_NUMBER_RE = re.compile(r"\A[1-9][0-9]*\Z")
PR_URL_RE = re.compile(
    r"\Ahttps://[A-Za-z0-9.-]+(?::[0-9]+)?/"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)"
    r"(?:/(?:files|commits|checks))?/?(?:[?#][^\s\x00-\x1f\x7f]*)?\Z"
)
SHA_RE = re.compile(r"\A[0-9a-fA-F]{7,64}\Z")
REPO_PART_RE = re.compile(r"\A[A-Za-z0-9_.-]+\Z")
COMMENT_ID_RE = re.compile(r"\A[1-9][0-9]*\Z")
NODE_ID_RE = re.compile(r"\A[A-Za-z0-9_+=/\-]{4,256}\Z")
BRANCH_FORBIDDEN_CHARS = frozenset('~^:?*[\\"')
MERGED_PR_PAGE_LIMIT = 200

REACTION_CONTENT_MAP: dict[str, str] = {
    "THUMBS_UP": "+1",
    "THUMBS_DOWN": "-1",
    "LAUGH": "laugh",
    "HOORAY": "hooray",
    "CONFUSED": "confused",
    "HEART": "heart",
    "ROCKET": "rocket",
    "EYES": "eyes",
}

REVIEW_THREADS_QUERY = """\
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

THREAD_COMMENTS_QUERY = """\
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

COMMENT_REACTIONS_QUERY = """\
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

ADD_REACTION_MUTATION = """\
mutation($subjectId: ID!, $content: ReactionContent!) {
  addReaction(input: {subjectId: $subjectId, content: $content}) {
    reaction {
      content
    }
  }
}"""

ADD_THREAD_REPLY_MUTATION = """\
mutation($threadId: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $threadId, body: $body}) {
    comment {
      id
    }
  }
}"""

RESOLVE_REVIEW_THREAD_MUTATION = """\
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread {
      id
      isResolved
    }
  }
}"""


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def validate_repo_slug(repo_slug: str) -> tuple[str, str]:
    if not isinstance(repo_slug, str) or repo_slug.count("/") != 1:
        raise ValueError(f"Invalid GitHub repository slug: {repo_slug!r}")
    owner, repo = repo_slug.split("/", 1)
    for part in (owner, repo):
        if (
            not part
            or part.startswith("-")
            or part in (".", "..")
            or not REPO_PART_RE.match(part)
        ):
            raise ValueError(f"Invalid GitHub repository slug: {repo_slug!r}")
    return owner, repo


def validate_sha(sha: str, label: str = "sha") -> str:
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        raise ValueError(f"Invalid {label}: {sha!r}")
    return sha


def validate_comment_id(comment_id: str) -> str:
    if not isinstance(comment_id, str) or not COMMENT_ID_RE.match(comment_id):
        raise ValueError(f"Invalid GitHub comment ID: {comment_id!r}")
    return comment_id


def validate_node_id(node_id: str, label: str = "node_id") -> str:
    if (
        not isinstance(node_id, str)
        or node_id.startswith("-")
        or ".." in node_id
        or not NODE_ID_RE.match(node_id)
    ):
        raise ValueError(f"Invalid GitHub {label}: {node_id!r}")
    return node_id


def validate_branch(branch: str) -> str:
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
            or ch in BRANCH_FORBIDDEN_CHARS
            for ch in branch
        )
    ):
        raise ValueError(f"Invalid branch name: {branch!r}")
    return branch


def parse_iso(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Invalid ISO-8601 timestamp: {ts!r}")
    normalized = ts.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_reaction_content(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    stripped = raw.strip()
    upper = stripped.upper()
    if upper in REACTION_CONTENT_MAP:
        return REACTION_CONTENT_MAP[upper]
    return stripped.lower()


def normalize_write_reaction(raw: str) -> str:
    """Normalize a thumbs-up or thumbs-down write reaction to ``+1`` or ``-1``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Invalid reaction value: {raw!r}")
    token = raw.strip().lower()
    if token in ("+1", "thumbs_up", "up", "👍"):
        return "+1"
    if token in ("-1", "thumbs_down", "down", "👎"):
        return "-1"
    raise ValueError(f"Unsupported reaction {raw!r}; expected '+1' or '-1'")


def reaction_to_graphql_enum(normalized_reaction: str) -> str:
    if normalized_reaction == "+1":
        return "THUMBS_UP"
    if normalized_reaction == "-1":
        return "THUMBS_DOWN"
    raise ValueError(f"Unsupported normalized reaction: {normalized_reaction!r}")


def parse_json(raw: str, context: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SCMError(f"Failed to parse JSON for {context}: {exc}") from exc


def parse_paginated_json_array(raw: str, context: str) -> list[Any]:
    """Parse single or concatenated JSON arrays emitted by paginated API responses."""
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
