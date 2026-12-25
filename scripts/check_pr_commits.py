#!/usr/bin/env python3
"""PR commit hygiene checker (Python 3.10+ stdlib only).

Detects process commits (wip/tmp/fixup!), merge commits on feature branches,
in-PR self-fix commits, excessive non-independent commits, and commit count overflow.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

PROCESS_PREFIX_RE = re.compile(
    r"^(?:(?:wip|tmp|temp)(?=$|[:\s(-])|(?:fixup!|squash!|amend!)(?=$|\s))",
    re.IGNORECASE,
)
MERGE_SUBJECT_RE = re.compile(
    r"^Merge\s+(?:branch|remote-tracking branch|pull request)\b", re.IGNORECASE
)
FIX_SUBJECT_RE = re.compile(r"^fix(?:\([^)]*\))?!?:", re.IGNORECASE)
CONVENTIONAL_SCOPE_RE = re.compile(r"^[a-z]+\(([^)]+)\)!?:", re.IGNORECASE)


@dataclass(frozen=True)
class PrCommit:
    sha: str
    subject: str
    parent_count: int
    files: tuple[str, ...]


@dataclass(frozen=True)
class PrCommitPolicy:
    max_commits: int = 5
    max_non_independent_commits: int = 2


@dataclass(frozen=True)
class PrCommitViolation:
    code: str
    message: str
    commits: tuple[str, ...]


@dataclass(frozen=True)
class PrCommitAnalysis:
    ok: bool
    commits: tuple[PrCommit, ...]
    non_independent_count: int
    violations: tuple[PrCommitViolation, ...]


DEFAULT_POLICY = PrCommitPolicy()


def _short_sha(sha: str) -> str:
    return sha[:7]


def _format_commit_ref(commit: PrCommit) -> str:
    return f"{_short_sha(commit.sha)} {commit.subject}"


def extract_commit_scope(subject: str) -> str | None:
    match = CONVENTIONAL_SCOPE_RE.match(subject.strip())
    if not match:
        return None
    scope = match.group(1).strip().lower()
    return scope or None


def analyze_pr_commits(
    commits: list[PrCommit], policy: PrCommitPolicy = DEFAULT_POLICY
) -> PrCommitAnalysis:
    violations: list[PrCommitViolation] = []
    touched_earlier: set[str] = set()

    for commit in commits:
        subject = commit.subject.strip()
        if PROCESS_PREFIX_RE.match(subject):
            violations.append(
                PrCommitViolation(
                    code="process_prefix",
                    message=f"检测到临时/过程提交：{_format_commit_ref(commit)}",
                    commits=(commit.sha,),
                )
            )

        if commit.parent_count > 1 or MERGE_SUBJECT_RE.match(subject):
            violations.append(
                PrCommitViolation(
                    code="merge_commit",
                    message=f"检测到特性分支合并提交：{_format_commit_ref(commit)}（请用 git rebase 同步主干而非 merge）",
                    commits=(commit.sha,),
                )
            )

        if (
            FIX_SUBJECT_RE.match(subject)
            and commit.files
            and all(f in touched_earlier for f in commit.files)
        ):
            violations.append(
                PrCommitViolation(
                    code="self_fix_commit",
                    message=f"检测到本 PR 内自我修复提交：{_format_commit_ref(commit)}（仅修改了本 PR 前序提交改动过的文件，应合并入对应功能点 commit）",
                    commits=(commit.sha,),
                )
            )

        touched_earlier.update(commit.files)

    scopes = [extract_commit_scope(c.subject) for c in commits]
    file_sets = [set(c.files) for c in commits]
    adjacency: list[list[int]] = [[] for _ in commits]
    shared_reasons: dict[tuple[int, int], set[str]] = {}

    for i in range(len(commits)):
        for j in range(i + 1, len(commits)):
            reasons: list[str] = []
            if scopes[i] and scopes[i] == scopes[j]:
                reasons.append(f"同 scope({scopes[i]})")
            overlap = sorted(file_sets[i] & file_sets[j])
            if overlap:
                reasons.append(f"重叠文件({', '.join(overlap[:2])})")
            if reasons:
                adjacency[i].append(j)
                adjacency[j].append(i)
                shared_reasons[(i, j)] = set(reasons)

    visited: set[int] = set()
    non_independent_indices: list[int] = []
    cluster_summaries: list[str] = []

    for i in range(len(commits)):
        if i in visited:
            continue
        queue: deque[int] = deque([i])
        component: list[int] = []
        visited.add(i)
        while queue:
            cur = queue.popleft()
            component.append(cur)
            for nxt in adjacency[cur]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)

        if len(component) >= 2:
            component.sort()
            non_independent_indices.extend(component)
            comp_reasons: set[str] = set()
            for a_idx in range(len(component)):
                for b_idx in range(a_idx + 1, len(component)):
                    pair = (component[a_idx], component[b_idx])
                    comp_reasons.update(shared_reasons.get(pair, set()))
            refs = " / ".join(_short_sha(commits[idx].sha) for idx in component)
            cluster_summaries.append(f"[{refs}]（{'，'.join(sorted(comp_reasons)[:3])}）")

    if len(non_independent_indices) > policy.max_non_independent_commits:
        violations.append(
            PrCommitViolation(
                code="non_independent_commits",
                message=(
                    f"单 PR 内存在 {len(non_independent_indices)} 个非独立提交"
                    f"（阈值：最多允许 {policy.max_non_independent_commits} 个，≥ {policy.max_non_independent_commits + 1} 个须按功能点合并）："
                    f"{'；'.join(cluster_summaries)}"
                ),
                commits=tuple(commits[idx].sha for idx in non_independent_indices),
            )
        )

    if len(commits) > policy.max_commits:
        violations.append(
            PrCommitViolation(
                code="too_many_commits",
                message=f"单 PR 共 {len(commits)} 个提交，超出上限 {policy.max_commits} 个；请按功能点整合 commit 后再推送。",
                commits=tuple(c.sha for c in commits),
            )
        )

    return PrCommitAnalysis(
        ok=len(violations) == 0,
        commits=tuple(commits),
        non_independent_count=len(non_independent_indices),
        violations=tuple(violations),
    )


def format_commit_summary_table(commits: tuple[PrCommit, ...]) -> str:
    if not commits:
        return "当前分支相对基线无新增提交。"
    lines = ["| Commit | 提交说明 | 改动文件数 |", "| :--- | :--- | ---: |"]
    for commit in commits:
        safe_subject = commit.subject.replace("|", "\\|")
        lines.append(f"| `{_short_sha(commit.sha)}` | {safe_subject} | {len(commit.files)} |")
    return "\n".join(lines)


def format_violation_report(analysis: PrCommitAnalysis, base_ref: str) -> str:
    lines = [
        "PR Commit 卫生检查未通过（存在未按功能点整理的细碎或过程提交）：",
        "",
        *[f"{idx + 1}. [{v.code}] {v.message}" for idx, v in enumerate(analysis.violations)],
        "",
        "当前提交列表：",
        *[f"  - {_format_commit_ref(c)} ({len(c.files)} 个文件)" for c in analysis.commits],
        "",
        "修复指引：",
        f"  1. 执行 git rebase -i {base_ref}，将同功能点或过程 fix 提交以 squash / fixup 合并为清晰的功能点 commit",
        "  2. 重新运行 python3 scripts/check_pr_commits.py 确认通过",
        "  3. 如分支已推过远端，使用 git push --force-with-lease 更新（禁止对 main 强推）",
    ]
    return "\n".join(lines)


def _run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _git_ref_exists(ref: str, cwd: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _resolve_default_base_ref(cwd: Path) -> str:
    for candidate in ("origin/main", "main"):
        if _git_ref_exists(candidate, cwd):
            return candidate
    raise RuntimeError("无法找到基线分支 origin/main 或 main，请通过 --base <ref> 显式指定。")


def read_git_commits(base_ref: str, head_ref: str, cwd: Path) -> list[PrCommit]:
    raw = _run_git(["log", "--reverse", "--format=%H%x1f%P%x1f%s", f"{base_ref}..{head_ref}"], cwd)
    if not raw:
        return []
    commits: list[PrCommit] = []
    for line in raw.splitlines():
        if not line:
            continue
        parts = line.split("\x1f", 2)
        sha = parts[0]
        parents_raw = parts[1] if len(parts) > 1 else ""
        subject = parts[2] if len(parts) > 2 else ""
        parent_count = len([p for p in parents_raw.split() if p])
        files_raw = _run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha], cwd)
        files = tuple(f for f in files_raw.splitlines() if f)
        commits.append(
            PrCommit(sha=sha, subject=subject, parent_count=parent_count, files=files)
        )
    return commits


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check PR commit hygiene against a base ref.")
    parser.add_argument("--base", default=None, help="Base git ref (default: origin/main or main).")
    parser.add_argument("--head", default="HEAD", help="Head git ref (default: HEAD).")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument(
        "--max-commits",
        type=int,
        default=DEFAULT_POLICY.max_commits,
        help="Maximum commits allowed in a single PR.",
    )
    parser.add_argument(
        "--max-non-independent",
        type=int,
        default=DEFAULT_POLICY.max_non_independent_commits,
        help="Maximum non-independent commits allowed in a single PR.",
    )
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cwd = Path(args.repo_root).resolve()

    if args.base is None and args.head == "HEAD":
        current_branch = _run_git(["branch", "--show-current"], cwd)
        if current_branch == "main":
            if args.json:
                sys.stdout.write(json.dumps({"ok": True, "skipped": "on_main_branch"}) + "\n")
            else:
                sys.stdout.write("当前位于 main 分支，跳过特性分支 PR Commit 卫生检查。\n")
            return 0

    try:
        base_ref = args.base or _resolve_default_base_ref(cwd)
        commits = read_git_commits(base_ref, args.head, cwd)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    policy = PrCommitPolicy(
        max_commits=args.max_commits,
        max_non_independent_commits=args.max_non_independent,
    )
    analysis = analyze_pr_commits(commits, policy=policy)

    if args.json:
        payload = {
            "baseRef": base_ref,
            "headRef": args.head,
            **asdict(analysis),
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    elif analysis.ok:
        sys.stdout.write(
            f"PR Commit 卫生检查通过（基线 {base_ref}，共 {len(commits)} 个功能点提交）：\n\n"
        )
        sys.stdout.write(format_commit_summary_table(analysis.commits) + "\n")
    else:
        sys.stderr.write(format_violation_report(analysis, base_ref) + "\n")

    return 0 if analysis.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
