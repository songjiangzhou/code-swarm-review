#!/usr/bin/env python3
"""LLM Wiki directory index generator and checker (Python 3.10+ stdlib only).

Anti-conflict rules:
- Flat single-level directory: docs/wiki/*.md (no nested subdirectories)
- Frontmatter allows and requires only: title, category, summary
- docs/wiki/index.md is deterministically generated with zero dates or counters
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent

CATEGORY_ORDER: tuple[str, ...] = (
    "架构与治理",
    "审查管线",
    "收敛与门禁",
    "反馈与记忆",
    "工程与门禁",
)

REQUIRED_FRONTMATTER_KEYS: tuple[str, ...] = ("title", "category", "summary")

FORBIDDEN_FRONTMATTER_KEYS: frozenset[str] = frozenset(
    {
        "updated",
        "last_modified",
        "last_updated",
        "date",
        "commits",
        "sources",
    }
)

EVERGREEN_DOCS: tuple[tuple[str, str, str], ...] = (
    (
        "内网 SCM 适配器指南",
        "../intranet-adapter-guide.md",
        "SCMAdapter 零 Fork 插件与内网适配、能力降级矩阵及契约测试接入",
    ),
    (
        "项目总览与配置参考",
        "../../README.md",
        "架构总览、安装方式、.csr/config.json 字段参考与日常调度示例",
    ),
    (
        "Swarm Review Skill 契约",
        "../../skills/csr-swarm-review/SKILL.md",
        "两阶段强收敛 PR 审查执行流水线与硬禁止条款",
    ),
    (
        "Review Feedback Sync Skill 契约",
        "../../skills/csr-review-feedback-sync/SKILL.md",
        "每日合并 PR 反馈采集、分类与噪声记忆更新契约",
    ),
    (
        "PR Comment Resolver Skill 契约",
        "../../skills/csr-pr-comment-resolver/SKILL.md",
        "PR 检视意见半自动分诊、点赞/点踩、定向修复与标记已解决契约",
    ),
)


@dataclass(frozen=True)
class RawFrontmatter:
    fields: dict[str, str]
    raw_keys: list[str]
    body: str


@dataclass(frozen=True)
class WikiFrontmatter:
    title: str
    category: str
    summary: str
    raw_keys: list[str]
    extra: dict[str, str]
    body: str


@dataclass(frozen=True)
class WikiPageMeta:
    file_name: str
    title: str
    category: str
    summary: str


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    changed: bool
    errors: list[str]


def strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def parse_raw_frontmatter(
    content: str, *, strict: bool = True
) -> tuple[RawFrontmatter | None, str | None]:
    normalized = content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    if not lines or lines[0].rstrip() != "---":
        return None, "Frontmatter 必须以首行 `---` 开头。"

    closing_idx = -1
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            closing_idx = i
            break
    if closing_idx == -1:
        return None, "Frontmatter 缺少结束分隔符 `---`。"

    raw_keys: list[str] = []
    fields: dict[str, str] = {}

    for i in range(1, closing_idx):
        line = lines[i]
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue
        if line[0].isspace():
            if strict:
                return None, f"Frontmatter 不支持缩进嵌套字段：{trimmed}"
            continue
        colon_idx = line.find(":")
        if colon_idx <= 0:
            if strict:
                return None, f"Frontmatter 行格式无效（缺少键或冒号）：{trimmed}"
            continue
        key = line[:colon_idx].strip()
        if not key:
            if strict:
                return None, f"Frontmatter 行缺少字段名：{trimmed}"
            continue
        value = strip_matching_quotes(line[colon_idx + 1 :].strip())
        raw_keys.append(key)
        fields[key] = value

    body = "\n".join(lines[closing_idx + 1 :])
    return RawFrontmatter(fields=fields, raw_keys=raw_keys, body=body), None


def parse_wiki_frontmatter(content: str) -> tuple[WikiFrontmatter | None, str | None]:
    raw, error = parse_raw_frontmatter(content, strict=True)
    if error or raw is None:
        return None, error

    missing = [k for k in REQUIRED_FRONTMATTER_KEYS if not raw.fields.get(k, "").strip()]
    if missing:
        return None, f"Frontmatter 缺少或存在空的必填字段：{'、'.join(missing)}"

    extra = {k: v for k, v in raw.fields.items() if k not in REQUIRED_FRONTMATTER_KEYS}
    return (
        WikiFrontmatter(
            title=raw.fields["title"],
            category=raw.fields["category"],
            summary=raw.fields["summary"],
            raw_keys=raw.raw_keys,
            extra=extra,
            body=raw.body,
        ),
        None,
    )


def _category_sort_key(category: str) -> tuple[int, str]:
    try:
        rank = CATEGORY_ORDER.index(category)
    except ValueError:
        rank = len(CATEGORY_ORDER)
    return (rank, category)


def render_wiki_index(pages: list[WikiPageMeta]) -> str:
    grouped: dict[str, list[WikiPageMeta]] = {}
    for page in pages:
        grouped.setdefault(page.category, []).append(page)

    lines: list[str] = [
        "<!-- 由 python3 scripts/wiki_index.py --write 自动生成，勿手改；不收录日期与统计数以消除合并冲突 -->",
        "",
        "# code-swarm-review 项目知识索引",
        "",
    ]

    for category in sorted(grouped.keys(), key=_category_sort_key):
        cat_pages = sorted(grouped[category], key=lambda p: p.file_name)
        lines.append(f"## {category}")
        lines.append("")
        for page in cat_pages:
            lines.append(f"- [{page.title}](./{page.file_name})：{page.summary}")
        lines.append("")

    lines.append("## 常青契约与操作手册")
    lines.append("")
    for label, href, desc in EVERGREEN_DOCS:
        lines.append(f"- [{label}]({href})：{desc}")

    return "\n".join(lines) + "\n"


def sync_wiki_index(wiki_dir: Path, *, check: bool = False) -> SyncResult:
    if not wiki_dir.exists() or not wiki_dir.is_dir():
        return SyncResult(
            ok=False,
            changed=False,
            errors=[f"知识库目录不存在或不是有效目录：{wiki_dir}"],
        )

    errors: list[str] = []
    nested = [
        entry.name
        for entry in sorted(wiki_dir.iterdir(), key=lambda p: p.name)
        if entry.is_dir()
    ]
    if nested:
        errors.append(
            f"docs/wiki/ 须保持扁平单层结构，发现禁止的子目录：{', '.join(nested)}"
        )

    if (wiki_dir / "log.md").exists():
        errors.append(
            "docs/wiki/log.md：禁止保留独立日志文件（Git 提交历史即日志）。"
        )

    page_files = sorted(
        entry.name
        for entry in wiki_dir.iterdir()
        if entry.is_file()
        and entry.name.endswith(".md")
        and entry.name not in {"index.md", "log.md"}
    )

    pages: list[WikiPageMeta] = []
    for file_name in page_files:
        raw_text = (wiki_dir / file_name).read_text(encoding="utf-8")
        parsed, error = parse_wiki_frontmatter(raw_text)
        if error or parsed is None:
            errors.append(f"{file_name}：{error}")
            continue
        forbidden = [k for k in parsed.raw_keys if k.lower() in FORBIDDEN_FRONTMATTER_KEYS]
        if forbidden:
            errors.append(
                f"{file_name}：Frontmatter 禁止包含易冲突字段（{'、'.join(forbidden)}）。"
            )
            continue
        unknown = [k for k in parsed.extra if k.lower() not in FORBIDDEN_FRONTMATTER_KEYS]
        if unknown:
            errors.append(
                f"{file_name}：Frontmatter 仅允许 title、category、summary 三个键，发现多余字段（{'、'.join(unknown)}）。"
            )
            continue
        pages.append(
            WikiPageMeta(
                file_name=file_name,
                title=parsed.title,
                category=parsed.category,
                summary=parsed.summary,
            )
        )

    if errors:
        return SyncResult(ok=False, changed=False, errors=errors)

    expected = render_wiki_index(pages)
    index_path = wiki_dir / "index.md"
    existing = index_path.read_text(encoding="utf-8") if index_path.exists() else None
    changed = existing != expected

    if check:
        if changed:
            return SyncResult(
                ok=False,
                changed=False,
                errors=[
                    f"{index_path} 与当前知识页不同步，请运行 `python3 scripts/wiki_index.py --write` 更新目录。"
                ],
            )
        return SyncResult(ok=True, changed=False, errors=[])

    if changed:
        index_path.write_text(expected, encoding="utf-8")
    return SyncResult(ok=True, changed=changed, errors=[])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate or check docs/wiki/index.md from flat docs/wiki/*.md pages."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Verify docs/wiki/index.md is up to date without modifying files.",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Write/update docs/wiki/index.md (default action).",
    )
    parser.add_argument(
        "--dir",
        default=str(REPO_ROOT / "docs" / "wiki"),
        help="Path to docs/wiki directory.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    wiki_dir = Path(args.dir).resolve()
    result = sync_wiki_index(wiki_dir, check=bool(args.check))
    if not result.ok:
        sys.stderr.write("Wiki 目录索引处理失败：\n")
        for err in result.errors:
            sys.stderr.write(f"  - {err}\n")
        return 1

    index_path = wiki_dir / "index.md"
    if args.check:
        sys.stdout.write(f"Wiki 目录索引检查通过（{index_path}）。\n")
    elif result.changed:
        sys.stdout.write(f"已更新 Wiki 目录索引：{index_path}。\n")
    else:
        sys.stdout.write(f"Wiki 目录索引已是最新：{index_path}。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
