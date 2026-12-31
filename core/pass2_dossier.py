"""Deterministic Pass 2 Dossier assembly and zero-candidate short-circuit helpers (L2)."""

from __future__ import annotations

from typing import Any

OPEN_PRIOR_STATUSES: frozenset[str] = frozenset({"open", "still_open", "author_disputed_p0"})


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def format_code_snippet(window: dict[str, Any] | None) -> dict[str, Any]:
    """Render a raw L1 source window dict into a line-numbered Pass 2 code snippet."""
    if not isinstance(window, dict):
        return {
            "status": "unavailable",
            "file": "",
            "reason": "unavailable",
            "text": "",
        }
    if window.get("status") != "ok":
        unavailable: dict[str, Any] = {
            "status": "unavailable",
            "file": str(window.get("file", "")),
            "reason": str(window.get("reason", "unavailable")),
            "text": "",
        }
        for coord_key in ("target_start", "target_end", "total_lines"):
            if coord_key in window:
                unavailable[coord_key] = _safe_int(window.get(coord_key), 0)
        return unavailable

    window_start = _safe_int(window.get("window_start"), 0)
    window_end = _safe_int(window.get("window_end"), 0)
    target_start = _safe_int(window.get("target_start"), 0)
    target_end = _safe_int(window.get("target_end"), 0)
    total_lines = _safe_int(window.get("total_lines"), 0)
    raw_lines = window.get("lines")
    lines = [str(line) for line in raw_lines] if isinstance(raw_lines, list) else []

    width = max(1, len(str(max(window_end, 1))))
    rendered: list[str] = []
    for offset, content in enumerate(lines):
        lineno = window_start + offset
        marker = ">" if target_start <= lineno <= target_end else " "
        rendered.append(f"{marker} {lineno:>{width}} | {content}")

    snippet: dict[str, Any] = {
        "status": "ok",
        "file": str(window.get("file", "")),
        "window_start": window_start,
        "window_end": window_end,
        "target_start": target_start,
        "target_end": target_end,
        "total_lines": total_lines,
        "text": "\n".join(rendered),
    }
    truncated_lines = _safe_int(window.get("truncated_lines"), 0)
    if truncated_lines > 0:
        snippet["truncated_lines"] = truncated_lines
    return snippet


def extract_open_prior_findings(preflight: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract open historical findings requiring Pass 2 verification from ``preflight``."""
    prior_state = preflight.get("prior_state")
    if not isinstance(prior_state, dict):
        return []
    raw_findings = prior_state.get("findings")
    if not isinstance(raw_findings, list):
        return []

    open_items: list[dict[str, Any]] = []
    for item in raw_findings:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "")).strip().lower()
        if status not in OPEN_PRIOR_STATUSES:
            continue
        raw_related = item.get("related_locations")
        related_locations: list[dict[str, Any]] = []
        if isinstance(raw_related, list):
            for loc in raw_related:
                if not isinstance(loc, dict) or not loc.get("file"):
                    continue
                related_locations.append(
                    {
                        "file": str(loc["file"]),
                        "start_line": _safe_int(loc.get("start_line"), 0),
                        "end_line": _safe_int(loc.get("end_line"), 0),
                    }
                )
        open_items.append(
            {
                "id": str(item.get("id", "")),
                "fp": str(item.get("fp", "")),
                "file": str(item.get("file", "")),
                "start_line": _safe_int(item.get("start_line"), 0),
                "end_line": _safe_int(item.get("end_line"), 0),
                "severity": str(item.get("severity", "")),
                "category": str(item.get("category", "")),
                "title": str(item.get("title", "")),
                "claim": str(item.get("claim", "")),
                "diff_scope": str(item.get("diff_scope", "in_diff")),
                "status": status,
                "round_introduced": _safe_int(item.get("round_introduced"), 0),
                "related_locations": related_locations,
            }
        )
    return open_items


def collect_dossier_locations(
    clustered: dict[str, Any],
    open_prior_findings: list[dict[str, Any]],
) -> list[tuple[str, int, int]]:
    """Collect deduplicated ``(file, start_line, end_line)`` coordinates for Dossier pre-packing."""
    locations: list[tuple[str, int, int]] = []
    seen: set[tuple[str, int, int]] = set()

    def _add(file_path: str, start_line: int, end_line: int) -> None:
        cleaned = file_path.strip()
        if not cleaned:
            return
        key = (cleaned, start_line, end_line)
        if key not in seen:
            seen.add(key)
            locations.append(key)

    for cluster in clustered.get("clusters", []):
        if not isinstance(cluster, dict):
            continue
        canonical = cluster.get("canonical")
        if isinstance(canonical, dict):
            _add(
                str(canonical.get("file", "")),
                _safe_int(canonical.get("start_line"), 0),
                _safe_int(canonical.get("end_line"), 0),
            )

    for finding in open_prior_findings:
        _add(
            str(finding.get("file", "")),
            _safe_int(finding.get("start_line"), 0),
            _safe_int(finding.get("end_line"), 0),
        )
        for loc in finding.get("related_locations", []):
            if isinstance(loc, dict):
                _add(
                    str(loc.get("file", "")),
                    _safe_int(loc.get("start_line"), 0),
                    _safe_int(loc.get("end_line"), 0),
                )
    return locations


def build_pass2_dossier(
    clustered: dict[str, Any],
    preflight: dict[str, Any],
    windows_by_loc: dict[tuple[str, int, int], dict[str, Any]],
) -> dict[str, Any]:
    """Build enriched Pass 2 Dossier with source snippets, compact context, and skip signal."""
    open_prior_raw = extract_open_prior_findings(preflight)

    enriched_clusters: list[dict[str, Any]] = []
    for cluster in clustered.get("clusters", []):
        if not isinstance(cluster, dict):
            continue
        entry = dict(cluster)
        canonical = entry.get("canonical")
        if isinstance(canonical, dict):
            key = (
                str(canonical.get("file", "")).strip(),
                _safe_int(canonical.get("start_line"), 0),
                _safe_int(canonical.get("end_line"), 0),
            )
            entry["code_snippet"] = format_code_snippet(windows_by_loc.get(key))
        enriched_clusters.append(entry)

    enriched_priors: list[dict[str, Any]] = []
    for finding in open_prior_raw:
        item = dict(finding)
        key = (
            str(item.get("file", "")).strip(),
            _safe_int(item.get("start_line"), 0),
            _safe_int(item.get("end_line"), 0),
        )
        item["code_snippet"] = format_code_snippet(windows_by_loc.get(key))
        enriched_related: list[dict[str, Any]] = []
        for loc in item.get("related_locations", []):
            loc_copy = dict(loc)
            loc_key = (
                str(loc_copy.get("file", "")).strip(),
                _safe_int(loc_copy.get("start_line"), 0),
                _safe_int(loc_copy.get("end_line"), 0),
            )
            loc_copy["code_snippet"] = format_code_snippet(windows_by_loc.get(loc_key))
            enriched_related.append(loc_copy)
        item["related_locations"] = enriched_related
        enriched_priors.append(item)

    raw_config = preflight.get("config")
    strictness = _safe_int(raw_config.get("strictness") if isinstance(raw_config, dict) else 2, 2)
    raw_checkout = preflight.get("checkout")
    checkout_ctx: dict[str, Any] = {}
    if isinstance(raw_checkout, dict):
        checkout_ctx = {
            "checkout_path": str(raw_checkout.get("checkout_path", "")),
            "graph_project_name": str(raw_checkout.get("graph_project_name", "")),
        }

    # Strictly skip Pass 2 only when there are zero candidate clusters AND zero open prior findings.
    # Never pre-prune P2 under strictness == 3 so Pass 2 retains full authority to upgrade P2 -> P1/P0.
    cluster_count = _safe_int(clustered.get("cluster_count"), len(enriched_clusters))
    can_skip_pass2 = cluster_count == 0 and len(enriched_priors) == 0

    return {
        "raw_count": _safe_int(clustered.get("raw_count"), 0),
        "cluster_count": cluster_count,
        "deduped_count": _safe_int(clustered.get("deduped_count"), 0),
        "can_skip_pass2": can_skip_pass2,
        "review_context": {
            "mode": str(preflight.get("mode", "FULL")).upper(),
            "strictness": strictness,
            "review_intent_md": str(preflight.get("review_intent_md", "")),
            "open_prior_findings": enriched_priors,
            "base_suppressed_rules_md": str(preflight.get("base_suppressed_rules_md", "")),
            "base_noise_memory": preflight.get("base_noise_memory", {}),
            "checkout": checkout_ctx,
        },
        "clusters": enriched_clusters,
        "alias_to_canonical": dict(clustered.get("alias_to_canonical", {})),
    }


def build_empty_verdicts_payload() -> dict[str, Any]:
    """Return a valid empty Pass 2 verdicts payload for deterministic zero-candidate short-circuit."""
    return {"verdicts": [], "prior_updates": {}}
