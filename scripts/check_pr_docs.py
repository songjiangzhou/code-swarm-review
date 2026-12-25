#!/usr/bin/env python3
"""LLM Wiki health & zero-residue docs gate (Python 3.10+ stdlib only).

Modes:
- `--wiki-only`: validate working tree docs/wiki/ health only (fast inner loop)
- Default / `--head <ref>`: validate git tree docs/wiki/ health + zero residue under
  docs/superpowers/ and docs/research/
- `--allow-draft-rfc`: only allow docs/superpowers/specs/*.md whose frontmatter declares
  `status: draft-rfc`, AND forbid any concurrent code/config changes in the diff.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from wiki_index import (  # noqa: E402
    FORBIDDEN_FRONTMATTER_KEYS,
    WikiPageMeta,
    parse_raw_frontmatter,
    parse_wiki_frontmatter,
    render_wiki_index,
)

FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
FENCE_CLOSE_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")
FORBIDDEN_HISTORY_HEADING_RE = re.compile(
    r"^##\s+(?:\d+(?:\.\d+)*\.?\s+)?(?:(?:演进史|变更日志|变更记录)(?=$|\s|[:：(\[（-])|(?:Changelog|History)\b)",
    re.IGNORECASE | re.MULTILINE,
)
RELATIVE_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[^)]*)?\)")
REFERENCE_LINK_DEF_RE = re.compile(
    r"^[ \t]{0,3}\[[^\]]+\]:[ \t]*<?([^>\s]+)>?(?:[ \t]+.*)?$", re.MULTILINE
)
INLINE_CODE_RE = re.compile(r"(`+)([\s\S]*?)\1")
IGNORED_LINK_PREFIX_RE = re.compile(r"^(?:https?:|mailto:|#)", re.IGNORECASE)
RESIDUE_DIR_RE = re.compile(r"^docs/(?:superpowers|research)/")
DRAFT_RFC_SPEC_RE = re.compile(r"^docs/superpowers/specs/.*\.md$")
CODE_PATH_RE = re.compile(
    "|".join(
        [
            r"^(?:core|scripts|tests|skills|\.github|\.agents)/",
            r"^pyproject\.toml$",
        ]
    )
)


@dataclass(frozen=True)
class WikiHealthResult:
    ok: bool
    violations: list[str]


@dataclass(frozen=True)
class PrDocsResult:
    ok: bool
    violations: list[str]
    draft_rfcs: list[str]


def strip_fenced_code_blocks(markdown: str) -> str:
    lines = markdown.splitlines()
    active_fence: tuple[str, int] | None = None
    out: list[str] = []

    for line in lines:
        if active_fence is not None:
            close_match = FENCE_CLOSE_RE.match(line)
            if (
                close_match
                and close_match.group(1)[0] == active_fence[0]
                and len(close_match.group(1)) >= active_fence[1]
            ):
                active_fence = None
            out.append("")
            continue

        open_match = FENCE_OPEN_RE.match(line)
        if open_match:
            fence = open_match.group(1)
            info = open_match.group(2) or ""
            if fence[0] == "~" or "`" not in info:
                active_fence = (fence[0], len(fence))
                out.append("")
                continue
        out.append(line)

    return "\n".join(out)


def _strip_inline_code_spans(markdown: str) -> str:
    return INLINE_CODE_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), markdown)


def _has_draft_rfc_status(content: str) -> bool:
    raw, error = parse_raw_frontmatter(content, strict=False)
    if error or raw is None:
        return False
    return raw.fields.get("status") == "draft-rfc"


def _validate_relative_target(
    file_name: str,
    page_dir: str,
    raw_target: str,
    repo_files: set[str],
    violations: list[str],
) -> None:
    if not raw_target or IGNORED_LINK_PREFIX_RE.match(raw_target):
        return
    target_path = re.split(r"[#?]", raw_target, maxsplit=1)[0]
    if not target_path:
        return
    normalized = posixpath.normpath(posixpath.join(page_dir, target_path)).rstrip("/")
    if normalized in repo_files:
        return
    prefix = f"{normalized}/"
    if any(f.startswith(prefix) for f in repo_files):
        return
    violations.append(
        f"docs/wiki/{file_name}：检测到断链 `{raw_target}`（解析路径 `{normalized}` 不存在于仓库中），请修复或移除。"
    )


def _check_relative_links(
    file_name: str,
    markdown_without_fences: str,
    repo_files: set[str],
    violations: list[str],
) -> None:
    page_dir = str(PurePosixPath("docs/wiki", file_name).parent)
    scan_text = _strip_inline_code_spans(markdown_without_fences)
    for match in RELATIVE_LINK_RE.finditer(scan_text):
        _validate_relative_target(file_name, page_dir, match.group(1), repo_files, violations)
    for match in REFERENCE_LINK_DEF_RE.finditer(scan_text):
        _validate_relative_target(file_name, page_dir, match.group(1), repo_files, violations)


def evaluate_wiki_health(
    *, wiki_files: dict[str, str], repo_files: set[str]
) -> WikiHealthResult:
    violations: list[str] = []

    if "log.md" in wiki_files:
        violations.append(
            "docs/wiki/log.md：禁止保留 docs/wiki/log.md（Git 提交历史即日志，独立日志文件会引发合并冲突）。"
        )

    page_file_names = sorted(
        name
        for name in wiki_files
        if name.endswith(".md") and name not in {"index.md", "log.md"}
    )

    pages: list[WikiPageMeta] = []
    has_frontmatter_error = False

    for file_name in page_file_names:
        if "/" in file_name:
            violations.append(
                f"docs/wiki/{file_name}：docs/wiki/ 须保持扁平单层结构，禁止嵌套子目录文件，请将知识页直接置于 docs/wiki/*.md。"
            )
            has_frontmatter_error = True
            continue

        parsed, error = parse_wiki_frontmatter(wiki_files[file_name])
        if error or parsed is None:
            violations.append(f"docs/wiki/{file_name}：{error}")
            has_frontmatter_error = True
            continue

        forbidden_keys = [
            k for k in parsed.raw_keys if k.lower() in FORBIDDEN_FRONTMATTER_KEYS
        ]
        if forbidden_keys:
            violations.append(
                f"docs/wiki/{file_name}：Frontmatter 禁止包含易冲突字段（{'、'.join(forbidden_keys)}）。"
            )
            has_frontmatter_error = True

        unknown_keys = [
            k for k in parsed.extra if k.lower() not in FORBIDDEN_FRONTMATTER_KEYS
        ]
        if unknown_keys:
            violations.append(
                f"docs/wiki/{file_name}：Frontmatter 仅允许 title、category、summary 三个键，发现未允许字段（{'、'.join(unknown_keys)}）。"
            )
            has_frontmatter_error = True

        pages.append(
            WikiPageMeta(
                file_name=file_name,
                title=parsed.title,
                category=parsed.category,
                summary=parsed.summary,
            )
        )

        stripped_body = strip_fenced_code_blocks(parsed.body)
        if FORBIDDEN_HISTORY_HEADING_RE.search(stripped_body):
            violations.append(
                f"docs/wiki/{file_name}：正文禁止包含集中式历史小节（如 `## 演进史` / `## 变更日志` / `## Changelog` / `## History`），请折叠为所属小节内的单行 `> 演进：...`。"
            )

        _check_relative_links(file_name, stripped_body, repo_files, violations)

    actual_index = wiki_files.get("index.md")
    if actual_index is not None:
        _check_relative_links(
            "index.md", strip_fenced_code_blocks(actual_index), repo_files, violations
        )

    if not has_frontmatter_error:
        expected_index = render_wiki_index(pages)
        if actual_index != expected_index:
            violations.append(
                "docs/wiki/index.md：目录索引不存在或与当前知识页不同步，请运行 `python3 scripts/wiki_index.py --write` 更新。"
            )
    elif actual_index is None:
        violations.append(
            "docs/wiki/index.md：缺少目录索引文件，请修复 Frontmatter 后运行 `python3 scripts/wiki_index.py --write` 生成。"
        )

    return WikiHealthResult(ok=len(violations) == 0, violations=violations)


def evaluate_pr_docs(
    *,
    wiki_files: dict[str, str],
    repo_files: set[str],
    all_tracked_files: list[str],
    changed_files: list[str],
    spec_contents: dict[str, str],
    allow_draft_rfc: bool,
    base_resolution_error: str | None = None,
) -> PrDocsResult:
    violations: list[str] = []
    wiki_res = evaluate_wiki_health(wiki_files=wiki_files, repo_files=repo_files)
    violations.extend(wiki_res.violations)

    residue_files = sorted(f for f in all_tracked_files if RESIDUE_DIR_RE.match(f))
    if not residue_files:
        return PrDocsResult(ok=len(violations) == 0, violations=violations, draft_rfcs=[])

    if not allow_draft_rfc:
        for file_path in residue_files:
            violations.append(
                f"残留临时规划/调研文档 `{file_path}`：主干仅允许沉淀在 `docs/wiki/*.md`。请先 ingest 编译进 Wiki 后删除临时文档。"
            )
        return PrDocsResult(ok=False, violations=violations, draft_rfcs=[])

    if base_resolution_error:
        violations.append(base_resolution_error)
        return PrDocsResult(ok=False, violations=violations, draft_rfcs=[])

    draft_rfcs: list[str] = []
    for file_path in residue_files:
        if not DRAFT_RFC_SPEC_RE.match(file_path):
            violations.append(
                f"Draft RFC 模式禁止残留非 Spec 文档 `{file_path}`：plans 与 research 必须执行 ingest 后删除。"
            )
            continue
        content = spec_contents.get(file_path)
        if content is None or not _has_draft_rfc_status(content):
            violations.append(
                f"Spec 文档 `{file_path}` 未在 Frontmatter 中声明 `status: draft-rfc`：进入实现阶段请 ingest 后删除，纯方案讨论请添加 `status: draft-rfc`。"
            )
            continue
        draft_rfcs.append(file_path)

    code_changes = [f for f in changed_files if CODE_PATH_RE.match(f)]
    if code_changes:
        sample = "、".join(code_changes[:10])
        violations.append(
            f"Draft RFC 模式禁止同时包含代码或配置改动（命中：{sample}）：存在代码变更时必须先完成 ingest 并删除 `docs/superpowers/specs/*.md`。"
        )

    return PrDocsResult(ok=len(violations) == 0, violations=violations, draft_rfcs=draft_rfcs)


def _run_git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout


def _git_ref_exists(ref: str, cwd: Path) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _resolve_base_ref(base: str | None, cwd: Path) -> str | None:
    if base:
        return base
    for candidate in ("origin/main", "main"):
        if _git_ref_exists(candidate, cwd):
            return candidate
    return None


def _walk_working_tree(root: Path) -> list[str]:
    results: list[str] = []
    ignored_dirs = {".git", ".csr", "__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        rel_dir = Path(dirpath).relative_to(root)
        for name in sorted(filenames):
            rel = rel_dir / name if rel_dir != Path(".") else Path(name)
            results.append(PurePosixPath(*rel.parts).as_posix())
    return sorted(results)


def load_working_tree_wiki(cwd: Path) -> tuple[dict[str, str], set[str]]:
    wiki_dir = cwd / "docs" / "wiki"
    wiki_files: dict[str, str] = {}
    if wiki_dir.is_dir():
        for path in sorted(wiki_dir.rglob("*.md")):
            if path.is_file():
                rel = path.relative_to(wiki_dir).as_posix()
                wiki_files[rel] = path.read_text(encoding="utf-8")
    repo_files = set(_walk_working_tree(cwd))
    return wiki_files, repo_files


def load_git_tree_pr_docs(
    cwd: Path, *, head_ref: str, base_ref: str | None
) -> tuple[dict[str, str], set[str], list[str], list[str], dict[str, str], str | None]:
    all_tracked = [
        line
        for line in _run_git(["ls-tree", "-r", "--name-only", head_ref], cwd).splitlines()
        if line
    ]
    repo_files = set(all_tracked)
    wiki_files: dict[str, str] = {}
    spec_contents: dict[str, str] = {}

    for rel in all_tracked:
        if rel.startswith("docs/wiki/") and rel.endswith(".md"):
            wiki_key = rel.removeprefix("docs/wiki/")
            wiki_files[wiki_key] = _run_git(["show", f"{head_ref}:{rel}"], cwd)
        elif DRAFT_RFC_SPEC_RE.match(rel):
            spec_contents[rel] = _run_git(["show", f"{head_ref}:{rel}"], cwd)

    changed_files: list[str] = []
    base_resolution_error: str | None = None
    resolved_base = _resolve_base_ref(base_ref, cwd)
    if not resolved_base or not _git_ref_exists(resolved_base, cwd):
        base_resolution_error = (
            "Draft RFC 模式无法解析基线分支（origin/main 或 main，或显式 --base 不存在），"
            "已按 fail-closed 拒绝放行；请先 fetch 基线分支或传 --base <ref>。"
        )
    else:
        try:
            merge_base = _run_git(["merge-base", resolved_base, head_ref], cwd).strip()
        except subprocess.CalledProcessError:
            merge_base = ""
        if not merge_base:
            base_resolution_error = (
                f"Draft RFC 模式无法计算 `{resolved_base}` 与 `{head_ref}` 的 merge-base（可能为浅克隆），"
                "已按 fail-closed 拒绝放行；请执行 `git fetch --unshallow` 后重试。"
            )
        else:
            changed_files = [
                line
                for line in _run_git(
                    ["diff", "--name-only", "--no-renames", merge_base, head_ref], cwd
                ).splitlines()
                if line
            ]

    return wiki_files, repo_files, all_tracked, changed_files, spec_contents, base_resolution_error


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate LLM Wiki health and enforce zero-residue temporary docs."
    )
    parser.add_argument(
        "--wiki-only",
        action="store_true",
        help="Validate working-tree docs/wiki/ health only (skip residue checks).",
    )
    parser.add_argument(
        "--head",
        default="HEAD",
        help="Git ref to inspect when not using --wiki-only (default: HEAD).",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Optional base git ref for diffing changed files under --allow-draft-rfc.",
    )
    parser.add_argument(
        "--allow-draft-rfc",
        action="store_true",
        help="Allow docs/superpowers/specs/*.md with `status: draft-rfc` when no code changed.",
    )
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT),
        help="Repository root directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cwd = Path(args.repo_root).resolve()

    if args.wiki_only:
        wiki_files, repo_files = load_working_tree_wiki(cwd)
        result = evaluate_wiki_health(wiki_files=wiki_files, repo_files=repo_files)
        if not result.ok:
            sys.stderr.write("LLM Wiki 健康检查未通过：\n")
            for v in result.violations:
                sys.stderr.write(f"  - {v}\n")
            return 1
        sys.stdout.write("LLM Wiki 健康检查通过（working tree）。\n")
        return 0

    (
        wiki_files,
        repo_files,
        all_tracked,
        changed_files,
        spec_contents,
        base_resolution_error,
    ) = load_git_tree_pr_docs(cwd, head_ref=args.head, base_ref=args.base)
    pr_res = evaluate_pr_docs(
        wiki_files=wiki_files,
        repo_files=repo_files,
        all_tracked_files=all_tracked,
        changed_files=changed_files,
        spec_contents=spec_contents,
        allow_draft_rfc=bool(args.allow_draft_rfc),
        base_resolution_error=base_resolution_error,
    )
    if not pr_res.ok:
        sys.stderr.write("文档与 LLM Wiki 门禁未通过：\n")
        for v in pr_res.violations:
            sys.stderr.write(f"  - {v}\n")
        return 1

    mode_note = "（允许纯方案 Draft RFC）" if args.allow_draft_rfc else "（严格零残留）"
    sys.stdout.write(f"文档与 LLM Wiki 门禁通过{mode_note}。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
