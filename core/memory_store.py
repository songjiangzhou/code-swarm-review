"""Disk persistence for cross-PR noise memory and auto-managed rules blocks (L1 infrastructure)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from core.io_ops import atomic_write_text, read_text_file, write_json_file
from core.models import NoiseMemory, to_dict

AUTO_RULES_START = "<!-- csr:auto-rules:start -->"
AUTO_RULES_END = "<!-- csr:auto-rules:end -->"

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


def load_noise_memory(path: str) -> NoiseMemory:
    """Load ``NoiseMemory`` from JSON, returning empty memory if the file is absent."""
    target = Path(path)
    if not target.exists():
        return NoiseMemory()

    raw = read_text_file(target)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in noise memory '{path}': {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in noise memory '{path}'")
    if "patterns" in data:
        if not isinstance(data["patterns"], dict):
            raise ValueError(f"Expected object for 'patterns' in noise memory '{path}'")
        str_fields = ("pattern_key", "category", "path_glob", "pattern_slug", "summary", "status")
        int_fields = ("shown", "adopted", "dismissed", "ignored", "thumbs_up", "thumbs_down")
        list_str_fields = ("sample_prs", "rationales")
        for pat_key, pat_val in data["patterns"].items():
            if not isinstance(pat_key, str) or not isinstance(pat_val, dict):
                raise ValueError(
                    f"Expected object for pattern '{pat_key}' in noise memory '{path}'"
                )
            for fname in str_fields:
                if fname in pat_val and not isinstance(pat_val[fname], str):
                    raise ValueError(
                        f"Expected string for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            for fname in int_fields:
                if fname in pat_val and (
                    isinstance(pat_val[fname], bool)
                    or not isinstance(pat_val[fname], int)
                    or pat_val[fname] < 0
                ):
                    raise ValueError(
                        f"Expected non-negative integer for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            for fname in list_str_fields:
                if fname in pat_val and (
                    not isinstance(pat_val[fname], list)
                    or not all(isinstance(item, str) for item in pat_val[fname])
                ):
                    raise ValueError(
                        f"Expected list of strings for 'patterns.{pat_key}.{fname}' in noise memory '{path}'"
                    )
            if "has_p0" in pat_val and not isinstance(pat_val["has_p0"], bool):
                raise ValueError(
                    f"Expected boolean for 'patterns.{pat_key}.has_p0' in noise memory '{path}'"
                )
    if "processed_findings" in data and (
        not isinstance(data["processed_findings"], list)
        or not all(isinstance(item, str) for item in data["processed_findings"])
    ):
        raise ValueError(
            f"Expected list of strings for 'processed_findings' in noise memory '{path}'"
        )
    if "false_positive_calibration" in data and (
        not isinstance(data["false_positive_calibration"], list)
        or not all(isinstance(item, dict) for item in data["false_positive_calibration"])
    ):
        raise ValueError(
            f"Expected list of objects for 'false_positive_calibration' in noise memory '{path}'"
        )

    return NoiseMemory.from_dict(data)


def save_noise_memory(memory: NoiseMemory, path: str) -> None:
    """Persist ``NoiseMemory`` as deterministic sorted JSON with a trailing newline."""
    write_json_file(path, to_dict(memory), sort_keys=True, ensure_ascii=True)


def _sanitize_markdown_inline(text: object) -> str:
    """Collapse whitespace/newlines and neutralize HTML comment delimiters."""
    cleaned = re.sub(r"\s+", " ", str(text))
    cleaned = cleaned.replace("<!--", "[!--").replace("-->", "--]")
    return cleaned.strip()


def _build_auto_rules_block(memory: NoiseMemory) -> str:
    lines: list[str] = [
        AUTO_RULES_START,
        "## Auto-Managed Review Rules",
        "",
        "_Managed by code-swarm-review feedback sync. Manual edits inside this block will be overwritten._",
        "",
        "### Suppressed Noise Patterns",
        "",
    ]

    protected_p0_keys = {
        str(entry.get("pattern_key", ""))
        for entry in memory.false_positive_calibration
        if isinstance(entry, dict)
        and str(entry.get("severity", "")).upper() == "P0"
        and entry.get("pattern_key")
    }
    suppressed = sorted(
        (
            pat
            for pat in memory.patterns.values()
            if pat.status == "suppressed"
            and not pat.has_p0
            and pat.pattern_key not in protected_p0_keys
        ),
        key=lambda pat: pat.pattern_key,
    )
    if not suppressed:
        lines.append("- _None currently suppressed._")
    else:
        for pat in suppressed:
            stats = (
                f"dismissed={pat.dismissed}, thumbs_down={pat.thumbs_down}, "
                f"ignored={pat.ignored}, adopted={pat.adopted}"
            )
            cat_safe = _sanitize_markdown_inline(pat.category)
            glob_safe = _sanitize_markdown_inline(pat.path_glob)
            slug_safe = _sanitize_markdown_inline(pat.pattern_slug)
            pattern_key = (
                _sanitize_markdown_inline(pat.pattern_key)
                or f"{cat_safe}|{glob_safe}|{slug_safe}"
            )
            summary = _sanitize_markdown_inline(pat.summary) or slug_safe
            detail = f"- `{pattern_key}` — {summary} ({stats})"
            sample_prs = [s for p in pat.sample_prs if (s := _sanitize_markdown_inline(p))]
            if sample_prs:
                detail += f" | PRs: {', '.join(sample_prs)}"
            rationales = [s for r in pat.rationales if (s := _sanitize_markdown_inline(r))]
            if rationales:
                detail += f" | Rationales: {'; '.join(rationales)}"
            lines.append(detail)

    lines.extend(
        [
            "",
            "### P0 False-Positive Calibration",
            "",
            "_P0 defects are never suppressed; verify these upstream guards during Pass 2 falsification._",
            "",
        ]
    )

    if not memory.false_positive_calibration:
        lines.append("- _No P0 calibration notes recorded._")
    else:
        for entry in memory.false_positive_calibration:
            pr_id = _sanitize_markdown_inline(entry.get("pr_id", ""))
            finding_id = _sanitize_markdown_inline(entry.get("finding_id", ""))
            pattern_key = _sanitize_markdown_inline(entry.get("pattern_key", ""))
            summary = _sanitize_markdown_inline(entry.get("summary", ""))
            rationale = _sanitize_markdown_inline(entry.get("rationale", ""))
            parts = [f"- `{pattern_key}`" if pattern_key else "- `P0`"]
            if pr_id or finding_id:
                parts.append(f"({pr_id}:{finding_id})")
            if summary:
                parts.append(f"— {summary}")
            if rationale:
                parts.append(f"| Guard/Rationale: {rationale}")
            lines.append(" ".join(parts))

    lines.append(AUTO_RULES_END)
    return "\n".join(lines)


def _find_auto_rules_span(content: str) -> tuple[int, int] | None:
    """Locate a standalone paired auto-rules marker span outside fenced code blocks."""
    in_fence_char = ""
    in_fence_len = 0
    latest_start: int | None = None
    offset = 0

    for line in content.splitlines(keepends=True):
        nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: -len(nl)] if nl else line

        if in_fence_char:
            stripped = body.lstrip(" ")
            indent = len(body) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(in_fence_char * in_fence_len)
                and stripped.rstrip(" \t").strip(in_fence_char) == ""
            ):
                in_fence_char = ""
                in_fence_len = 0
            offset += len(line)
            continue

        fence_match = _FENCE_OPEN_RE.match(body)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2)
            if marker[0] != "`" or "`" not in info:
                in_fence_char = marker[0]
                in_fence_len = len(marker)
                offset += len(line)
                continue

        trimmed = body.strip()
        if trimmed == AUTO_RULES_START:
            latest_start = offset + body.index(AUTO_RULES_START)
        elif trimmed == AUTO_RULES_END and latest_start is not None:
            end_idx = offset + body.index(AUTO_RULES_END) + len(AUTO_RULES_END)
            return latest_start, end_idx

        offset += len(line)

    return None


def split_rules_md(rules_md: str) -> tuple[str, str]:
    """Split ``.csr/rules.md`` into ``(manual_positive_md, auto_managed_md)``.

    The manual positive section excludes ``<!-- csr:auto-rules:start/end -->`` so
    Pass 1 can receive repository rules without historical noise-suppression bias,
    while Pass 2 retains full visibility of the auto-managed suppression block.
    """
    if not rules_md or not rules_md.strip():
        return "", ""
    span = _find_auto_rules_span(rules_md)
    if span is None:
        return rules_md.strip(), ""
    start_idx, end_idx = span
    before = rules_md[:start_idx].strip()
    after = rules_md[end_idx:].strip()
    positive_parts = [part for part in (before, after) if part]
    return "\n\n".join(positive_parts), rules_md[start_idx:end_idx].strip()


def sync_auto_rules_md(rules_path: str, memory: NoiseMemory) -> str:
    """Update only the auto-managed block in ``rules_path`` without altering human rules."""
    target = Path(rules_path)
    block = _build_auto_rules_block(memory)

    if not target.exists():
        new_content = block + "\n"
        atomic_write_text(target, new_content, preserve_newlines=True)
        return new_content

    existing = read_text_file(target, preserve_newlines=True)

    span = _find_auto_rules_span(existing)
    if span is not None:
        start_idx, end_idx = span
        new_content = existing[:start_idx] + block + existing[end_idx:]
    elif not existing:
        new_content = block + "\n"
    elif existing.endswith("\n\n") or existing.endswith("\r\n\r\n"):
        new_content = existing + block + "\n"
    elif existing.endswith("\n") or existing.endswith("\r\n"):
        new_content = existing + "\n" + block + "\n"
    else:
        new_content = existing + "\n\n" + block + "\n"

    atomic_write_text(target, new_content, preserve_newlines=True)
    return new_content
