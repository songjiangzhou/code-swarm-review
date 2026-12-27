"""Deterministic finding fingerprints and HTML metadata comment codecs."""

from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import re
import unicodedata
import urllib.parse
from typing import Any

OUTSIDE_DIFF_TAG = "<!-- csr:outside-diff version=1 -->"

_STATE_TAG_RE = re.compile(r"<!--\s*csr:state\s+(.*?)-->", re.DOTALL)
_FINDING_TAG_RE = re.compile(r"<!--\s*csr:finding\s+(.*?)-->", re.DOTALL)
_OUTSIDE_DIFF_TAG_RE = re.compile(r"<!--\s*csr:outside-diff(?:\s+[^>]*)?-->", re.DOTALL)
_KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)=([^\s]*)")
_DISMISS_CMD_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?dismiss[ \t]+(F-\d+)[ \t]*:[ \t]*([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_SCORE_RE = re.compile(r"\A([0-5])(?:/5)?\Z")
_LINES_RE = re.compile(r"^(\d+)-(\d+)$")


def _strip_markdown_fences_and_quotes(body: str) -> str:
    """Replace Markdown fenced code blocks and blockquote lines with blank lines."""
    out_lines: list[str] = []
    in_fence_char = ""
    in_fence_len = 0

    for line in body.splitlines(keepends=True):
        nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        content = line[:-len(nl)] if nl else line

        if in_fence_char:
            stripped = content.lstrip(" ")
            indent = len(content) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(in_fence_char * in_fence_len)
                and stripped.rstrip(" \t").strip(in_fence_char) == ""
            ):
                in_fence_char = ""
                in_fence_len = 0
            out_lines.append(nl)
            continue

        fence_match = _FENCE_OPEN_RE.match(content)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2)
            # Per CommonMark, backtick fence info strings cannot contain backticks.
            if marker[0] != "`" or "`" not in info:
                in_fence_char = marker[0]
                in_fence_len = len(marker)
                out_lines.append(nl)
                continue

        if content.lstrip(" \t").startswith(">"):
            out_lines.append(nl)
            continue

        out_lines.append(line)

    return "".join(out_lines)


def _find_inline_code_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` ranges of CommonMark inline code spans."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "`":
            i += 1
            continue
        start = i
        while i < n and text[i] == "`":
            i += 1
        tick_len = i - start
        j = i
        found_end: int | None = None
        while j < n:
            # Inline code spans do not cross blank lines (paragraph boundaries).
            if text[j] == "\n":
                k = j + 1
                while k < n and text[k] in (" ", "\t", "\r"):
                    k += 1
                if k < n and text[k] == "\n":
                    break
            if text[j] == "`":
                close_start = j
                while j < n and text[j] == "`":
                    j += 1
                if j - close_start == tick_len:
                    found_end = j
                    break
                continue
            j += 1
        if found_end is not None:
            spans.append((start, found_end))
            i = found_end
    return spans


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Replace characters inside ``spans`` with spaces while preserving newlines."""
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        for idx in range(start, end):
            if chars[idx] not in ("\n", "\r"):
                chars[idx] = " "
    return "".join(chars)


def _strip_markdown_non_metadata(body: str) -> str:
    """Strip Markdown fences, blockquotes, and inline code before parsing CSR tags."""
    cleaned = _strip_markdown_fences_and_quotes(body)
    return _mask_spans(cleaned, _find_inline_code_spans(cleaned))


def _normalize_file_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned.lstrip("/"))
    return "" if norm == "." else norm


def _normalize_symbol(symbol: str) -> str:
    return re.sub(r"\s+", " ", symbol.strip()).lower()


def _normalize_category(category: str) -> str:
    norm = re.sub(r"[\s_]+", "-", category.strip().lower())
    return re.sub(r"-+", "-", norm).strip("-")


def slugify_claim(text: str, max_len: int = 48) -> str:
    """Normalize a claim or title into a stable lowercase hyphenated slug."""
    normalized = unicodedata.normalize("NFKC", text).strip().lower()
    slug = re.sub(r"(?:[^\w]|_)+", "-", normalized).strip("-")
    if max_len > 0 and len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug


def _validate_tag_token(name: str, value: str, *, allow_empty: bool = False) -> str:
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"Tag field '{name}' cannot be empty")
    if "-->" in cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Tag field '{name}' contains invalid characters: {value!r}")
    return cleaned


def compute_finding_fp(file: str, symbol: str, category: str, claim_slug: str) -> str:
    """Compute a stable 12-hex-char sha256 fingerprint for a finding."""
    parts = (
        _normalize_file_path(file),
        _normalize_symbol(symbol),
        _normalize_category(category),
        slugify_claim(claim_slug, max_len=0),
    )
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]


def _encode_id_list(name: str, ids: list[str] | tuple[str, ...]) -> str:
    cleaned_ids: list[str] = []
    for fid in ids:
        tok = _validate_tag_token(name, fid)
        if "," in tok:
            raise ValueError(f"Finding ID cannot contain comma: {fid!r}")
        cleaned_ids.append(tok)
    return ",".join(cleaned_ids) if cleaned_ids else "none"


def _parse_id_list(raw: str) -> list[str]:
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        return []
    return [item.strip() for item in stripped.split(",") if item.strip()]


def encode_state_tag(
    round_num: int,
    commit: str,
    score: int | str,
    open_ids: list[str] | tuple[str, ...],
    *,
    dismissed_ids: list[str] | tuple[str, ...] | None = None,
    addressed_ids: list[str] | tuple[str, ...] | None = None,
    history: dict[int | str, str] | None = None,
) -> str:
    """Encode PR review convergence state as an HTML comment tag."""
    if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 0:
        raise ValueError(f"Invalid round_num: {round_num!r}")
    commit_tok = _validate_tag_token("commit", commit)

    if isinstance(score, int) and not isinstance(score, bool):
        if not (0 <= score <= 5):
            raise ValueError(f"Score out of range 0..5: {score!r}")
        score_tok = f"{score}/5"
    else:
        raw_score = _validate_tag_token("score", str(score))
        match = _SCORE_RE.match(raw_score)
        if not match:
            raise ValueError(f"Invalid score token: {score!r}")
        score_tok = f"{match.group(1)}/5"

    parts = [
        "csr:state version=1",
        f"round={round_num}",
        f"commit={commit_tok}",
        f"score={score_tok}",
        f"open={_encode_id_list('open_ids[]', open_ids)}",
    ]
    if dismissed_ids is not None:
        parts.append(f"dismissed={_encode_id_list('dismissed_ids[]', dismissed_ids)}")
    if addressed_ids is not None:
        parts.append(f"addressed={_encode_id_list('addressed_ids[]', addressed_ids)}")
    if history:
        items: list[tuple[int, str]] = []
        for raw_rnd, raw_sha in history.items():
            if isinstance(raw_rnd, bool):
                raise ValueError(f"Invalid history round: {raw_rnd!r}")
            try:
                rnd_int = int(raw_rnd)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid history round: {raw_rnd!r}") from exc
            if rnd_int < 0:
                raise ValueError(f"Invalid history round: {raw_rnd!r}")
            sha_tok = _validate_tag_token(f"history[{rnd_int}]", raw_sha)
            if "," in sha_tok or ":" in sha_tok:
                raise ValueError(f"Invalid characters in history commit SHA: {raw_sha!r}")
            items.append((rnd_int, sha_tok))
        items.sort(key=lambda pair: pair[0])
        parts.append(f"history={','.join(f'{r}:{s}' for r, s in items)}")
    return f"<!-- {' '.join(parts)} -->"


def _parse_history_kv(raw_history: str) -> dict[int, str]:
    history: dict[int, str] = {}
    for entry in raw_history.split(","):
        cleaned = entry.strip()
        if ":" not in cleaned:
            continue
        rnd_str, sha_str = cleaned.split(":", 1)
        sha_clean = sha_str.strip()
        if not sha_clean:
            continue
        try:
            rnd_int = int(rnd_str.strip())
        except ValueError:
            continue
        if rnd_int >= 0:
            history[rnd_int] = sha_clean
    return dict(sorted(history.items()))


def parse_state_tag(body: str) -> dict[str, Any] | None:
    """Parse the last valid ``<!-- csr:state ... -->`` tag from a comment body."""
    if not body:
        return None
    parsed: dict[str, Any] | None = None
    for match in _STATE_TAG_RE.finditer(_strip_markdown_non_metadata(body)):
        kv = dict(_KV_RE.findall(match.group(1)))
        if "round" not in kv or "commit" not in kv or "score" not in kv:
            continue
        try:
            round_num, version = int(kv["round"]), int(kv.get("version", "1"))
        except ValueError:
            continue
        commit = kv["commit"].strip()
        score_match = _SCORE_RE.match(kv["score"].strip())
        if round_num < 0 or version < 1 or not commit or not score_match:
            continue
        parsed = {
            "version": version,
            "round": round_num,
            "commit": commit,
            "score": int(score_match.group(1)),
            "open_ids": _parse_id_list(kv.get("open", "")),
        }
        if "dismissed" in kv:
            parsed["dismissed_ids"] = _parse_id_list(kv["dismissed"])
        if "addressed" in kv:
            parsed["addressed_ids"] = _parse_id_list(kv["addressed"])
        if "history" in kv and (hist := _parse_history_kv(kv["history"])):
            parsed["history"] = hist
    return parsed


_MAX_DETAIL_TOKEN_LEN = 32768


def _norm_related_loc(
    item: Any, f_key: str, s_key: str, e_key: str
) -> tuple[str, int, int] | None:
    if not isinstance(item, dict):
        return None
    path = _normalize_file_path(str(item.get(f_key) or ""))
    s_raw, e_raw = item.get(s_key), item.get(e_key)
    if not path or isinstance(s_raw, bool) or not isinstance(s_raw, int) or s_raw < 0:
        return None
    e_val = s_raw if (isinstance(e_raw, bool) or not isinstance(e_raw, int) or e_raw < 0) else e_raw
    if s_raw > 0 and e_val > 0 and e_val < s_raw:
        s_raw, e_val = e_val, s_raw
    return path, s_raw, e_val


def _encode_finding_detail(
    *,
    title: str | None = None,
    claim: str | None = None,
    suggested_fix: str | None = None,
    suggested_fix_code: str | None = None,
    related_locations: list[dict[str, Any]] | None = None,
) -> str | None:
    payload: dict[str, Any] = {}
    for short_key, val, strip_val in (
        ("t", title, True), ("c", claim, True), ("f", suggested_fix, True), ("fc", suggested_fix_code, False)
    ):
        if val and val.strip():
            payload[short_key] = val.strip() if strip_val else val
    if related_locations:
        encoded_locs = [
            {"f": p, "s": s, "e": e}
            for loc in related_locations
            if (norm := _norm_related_loc(loc, "file", "start_line", "end_line")) is not None
            for p, s, e in (norm,)
        ]
        if encoded_locs:
            payload["rl"] = encoded_locs
    if not payload:
        return None
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_finding_detail(token: str) -> dict[str, Any]:
    cleaned = token.strip()
    if not cleaned or len(cleaned) > _MAX_DETAIL_TOKEN_LEN:
        return {}
    padded = cleaned + ("=" * (-len(cleaned) % 4))
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {
        full_key: val
        for short_key, full_key in (("t", "title"), ("c", "claim"), ("f", "suggested_fix"), ("fc", "suggested_fix_code"))
        if isinstance(val := data.get(short_key), str) and val.strip()
    }
    raw_locs = data.get("rl")
    if isinstance(raw_locs, list):
        decoded_locs = [
            {"file": p, "start_line": s, "end_line": e}
            for item in raw_locs
            if (norm := _norm_related_loc(item, "f", "s", "e")) is not None
            for p, s, e in (norm,)
        ]
        if decoded_locs:
            out["related_locations"] = decoded_locs
    return out


def encode_finding_tag(
    finding_id: str,
    fp: str,
    severity: str,
    category: str,
    scope: str,
    round_num: int,
    *,
    commit: str | None = None,
    file_path: str | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    title: str | None = None,
    claim: str | None = None,
    suggested_fix: str | None = None,
    suggested_fix_code: str | None = None,
    related_locations: list[dict[str, Any]] | None = None,
) -> str:
    """Encode a finding's identity metadata as an HTML comment tag."""
    if isinstance(round_num, bool) or not isinstance(round_num, int) or round_num < 0:
        raise ValueError(f"Invalid round_num: {round_num!r}")
    parts = [
        "csr:finding version=1",
        f"id={_validate_tag_token('finding_id', finding_id)}",
        f"fp={_validate_tag_token('fp', fp)}",
        f"severity={_validate_tag_token('severity', severity).upper()}",
        f"category={_validate_tag_token('category', category)}",
        f"scope={_validate_tag_token('scope', scope)}",
        f"round={round_num}",
    ]
    if commit is not None and commit.strip():
        parts.append(f"commit={_validate_tag_token('commit', commit)}")
    if file_path is not None:
        norm_path = _normalize_file_path(file_path)
        if norm_path:
            parts.append(f"file={urllib.parse.quote(norm_path, safe='/._-')}")
    if start_line is not None or end_line is not None:
        s_val = 0 if start_line is None else start_line
        e_val = s_val if end_line is None else end_line
        if isinstance(s_val, bool) or not isinstance(s_val, int) or s_val < 0:
            raise ValueError(f"Invalid start_line: {start_line!r}")
        if isinstance(e_val, bool) or not isinstance(e_val, int) or e_val < 0:
            raise ValueError(f"Invalid end_line: {end_line!r}")
        if s_val > 0 or e_val > 0:
            if s_val == 0:
                s_val = e_val
            elif e_val == 0:
                e_val = s_val
            elif e_val < s_val:
                s_val, e_val = e_val, s_val
            parts.append(f"lines={s_val}-{e_val}")
    detail_tok = _encode_finding_detail(
        title=title, claim=claim, suggested_fix=suggested_fix,
        suggested_fix_code=suggested_fix_code, related_locations=related_locations,
    )
    if detail_tok:
        parts.append(f"detail={detail_tok}")
    return f"<!-- {' '.join(parts)} -->"


def parse_finding_tags(body: str) -> list[dict[str, Any]]:
    """Extract all valid ``<!-- csr:finding ... -->`` tags from a comment body."""
    if not body:
        return []
    results: list[dict[str, Any]] = []
    for match in _FINDING_TAG_RE.finditer(_strip_markdown_non_metadata(body)):
        kv = dict(_KV_RE.findall(match.group(1)))
        finding_id, fp = kv.get("id", "").strip(), kv.get("fp", "").strip()
        if not finding_id or not fp:
            continue
        try:
            version = max(1, int(kv.get("version", "1")))
        except ValueError:
            version = 1
        try:
            round_num = int(kv.get("round", "1"))
        except ValueError:
            round_num = 1
        round_num = 1 if round_num < 0 else round_num
        raw_sev = kv.get("severity", "P2").strip().upper()
        raw_scope = kv.get("scope", "in_diff").strip().lower()
        entry: dict[str, Any] = {
            "version": version,
            "id": finding_id,
            "fp": fp,
            "severity": raw_sev if raw_sev in ("P0", "P1", "P2") else "P2",
            "category": kv.get("category", "general").strip() or "general",
            "scope": raw_scope if raw_scope in ("in_diff", "outside_diff") else "in_diff",
            "round": round_num,
        }
        if commit_val := kv.get("commit", "").strip():
            entry["commit"] = commit_val
        if file_val := kv.get("file", "").strip():
            entry["file"] = urllib.parse.unquote(file_val)
        if (lines_val := kv.get("lines", "").strip()) and (lm := _LINES_RE.fullmatch(lines_val)):
            entry["start_line"], entry["end_line"] = int(lm.group(1)), int(lm.group(2))
        if detail_val := kv.get("detail", "").strip():
            entry.update(_decode_finding_detail(detail_val))
        results.append(entry)
    return results


def has_outside_diff_tag(body: str) -> bool:
    """Return True if ``body`` carries the ``<!-- csr:outside-diff ... -->`` marker."""
    return bool(body and _OUTSIDE_DIFF_TAG_RE.search(_strip_markdown_non_metadata(body)))


def is_csr_metadata_comment(body: str) -> bool:
    """Return True if ``body`` contains any CSR state, finding, or outside-diff tag."""
    if not body:
        return False
    cleaned = _strip_markdown_non_metadata(body)
    return bool(_STATE_TAG_RE.search(cleaned) or _FINDING_TAG_RE.search(cleaned) or _OUTSIDE_DIFF_TAG_RE.search(cleaned))


def parse_dismiss_commands(body: str) -> list[tuple[str, str]]:
    """Parse ``dismiss <ID>: <reason>`` commands from comment text."""
    if not body:
        return []
    stripped = _strip_markdown_fences_and_quotes(body)
    code_spans = _find_inline_code_spans(stripped)
    comment_spans = [
        (m.start(), m.end())
        for m in _HTML_COMMENT_RE.finditer(stripped)
        if not any(s <= m.start() < e for s, e in code_spans)
    ]
    commands: list[tuple[str, str]] = []
    for match in _DISMISS_CMD_RE.finditer(_mask_spans(stripped, comment_spans)):
        if any(s <= match.start() < e for s, e in code_spans):
            continue
        if reason := match.group(2).strip():
            commands.append((match.group(1).upper(), reason))
    return commands
