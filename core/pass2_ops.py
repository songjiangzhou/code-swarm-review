"""Deterministic Pass 1 pre-clustering and Pass 2 merge/refinement helpers (L2)."""

from __future__ import annotations

import posixpath
import re
from dataclasses import replace
from typing import Any

from core.fingerprints import compute_finding_fp, slugify_claim
from core.models import Pass1Finding, Pass2Verdict, RelatedLocation, TrackedFinding, to_dict

_SEVERITY_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}
_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})


def norm_dedup_file(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned.lstrip("/"))
    return "" if norm == "." else norm


def norm_dedup_category(category: str) -> str:
    norm = re.sub(r"[\s_]+", "-", category.strip().lower())
    return re.sub(r"-+", "-", norm).strip("-")


def severity_rank(severity: str) -> int:
    return _SEVERITY_ORDER.get(severity.strip().upper(), 99)


def _norm_bounds(start_line: int, end_line: int) -> tuple[int, int]:
    if start_line > 0 and end_line > 0 and end_line < start_line:
        return end_line, start_line
    s = max(0, start_line)
    e = max(s, end_line) if end_line > 0 else s
    return s, e


def _ranges_overlap_or_close(a: Pass1Finding, b: Pass1Finding, proximity: int) -> bool:
    if norm_dedup_file(a.file) != norm_dedup_file(b.file):
        return False
    a_start, a_end = _norm_bounds(a.start_line, a.end_line)
    b_start, b_end = _norm_bounds(b.start_line, b.end_line)
    same_cat = norm_dedup_category(a.category) == norm_dedup_category(b.category)
    same_slice = bool(a.slice_id.strip() and b.slice_id.strip() and a.slice_id.strip() == b.slice_id.strip())
    if a_start == 0 or b_start == 0:
        a_sym = a.evidence_symbols[0].strip().lower() if a.evidence_symbols else ""
        b_sym = b.evidence_symbols[0].strip().lower() if b.evidence_symbols else ""
        return a_start == b_start and same_cat and a_sym == b_sym
    if same_slice:
        # Never pre-cluster two distinct bugs inside the same slice unless same category & truly overlapping.
        return same_cat and a_start <= b_end and b_start <= a_end
    effective_prox = proximity if same_cat else 0
    return a_start <= b_end + effective_prox and b_start <= a_end + effective_prox


def cluster_pass1_findings(
    findings: list[Pass1Finding],
    *,
    line_proximity: int = 5,
) -> dict[str, Any]:
    """Deterministically cluster cross-slice Pass 1 findings by ``(file, line_overlap)``."""
    indexed = list(enumerate(findings))
    indexed.sort(
        key=lambda item: (
            severity_rank(item[1].severity),
            0 if item[1].diff_scope.strip().lower() == "in_diff" else 1,
            norm_dedup_file(item[1].file),
            _norm_bounds(item[1].start_line, item[1].end_line)[0],
            item[1].temp_id,
            _norm_bounds(item[1].start_line, item[1].end_line)[1],
            item[0],
        )
    )

    groups: list[list[tuple[int, Pass1Finding]]] = []
    for orig_idx, cand in indexed:
        placed = False
        for group in groups:
            # Compare strictly against the cluster anchor to prevent single-link chain cascades.
            if _ranges_overlap_or_close(cand, group[0][1], line_proximity):
                group.append((orig_idx, cand))
                placed = True
                break
        if not placed:
            groups.append([(orig_idx, cand)])

    groups.sort(key=lambda grp: min(idx for idx, _ in grp))

    clusters: list[dict[str, Any]] = []
    alias_to_canonical: dict[str, str] = {}
    for cluster_idx, group in enumerate(groups, start=1):
        winner = group[0][1]
        canonical = replace(winner, evidence_symbols=list(winner.evidence_symbols))
        aliases = [member.temp_id for _, member in group[1:]]
        for alias_id in aliases:
            alias_to_canonical[alias_id] = canonical.temp_id

        member_slices = sorted({member.slice_id for _, member in group if member.slice_id})
        member_notes = [
            {
                "temp_id": member.temp_id,
                "slice_id": member.slice_id,
                "file": member.file,
                "start_line": member.start_line,
                "end_line": member.end_line,
                "severity": member.severity,
                "category": member.category,
                "diff_scope": member.diff_scope,
                "title": member.title,
                "claim": member.claim,
            }
            for _, member in group
        ]
        clusters.append(
            {
                "cluster_id": f"C-{cluster_idx:03d}",
                "canonical_temp_id": canonical.temp_id,
                "alias_temp_ids": aliases,
                "member_temp_ids": [canonical.temp_id, *aliases],
                "member_slices": member_slices,
                "canonical": to_dict(canonical),
                "member_notes": member_notes,
            }
        )

    return {
        "raw_count": len(findings),
        "cluster_count": len(clusters),
        "deduped_count": len(findings) - len(clusters),
        "clusters": clusters,
        "alias_to_canonical": alias_to_canonical,
    }


def expand_clustered_verdicts(
    pass1_findings: list[Pass1Finding],
    verdicts: list[Pass2Verdict],
    alias_to_canonical: dict[str, str] | None,
    *,
    incremental: bool = False,
) -> list[Pass2Verdict]:
    """Expand canonical cluster verdicts onto omitted alias ``temp_id`` entries deterministically."""
    if not alias_to_canonical:
        return list(verdicts)

    explicit_ids = {v.temp_id for v in verdicts}
    by_id = {v.temp_id: v for v in verdicts}
    pass1_by_id = {f.temp_id: f for f in pass1_findings}
    expanded = list(verdicts)

    for finding in pass1_findings:
        tid = finding.temp_id
        if tid in explicit_ids:
            continue
        canonical_id = alias_to_canonical.get(tid)
        if not canonical_id or canonical_id not in by_id:
            continue
        parent = by_id[canonical_id]
        parent_verdict = parent.verdict.strip().upper()
        parent_reason = (parent.reason_code or "").strip().lower()
        parent_p1 = pass1_by_id.get(canonical_id)
        parent_p1_sev = parent_p1.severity.strip().upper() if parent_p1 is not None else ""
        calibrated_parent_sev = parent.severity.strip().upper()
        if calibrated_parent_sev not in _VALID_SEVERITIES:
            calibrated_parent_sev = parent_p1_sev if parent_p1_sev in _VALID_SEVERITIES else "P2"
        parent_is_p0 = calibrated_parent_sev == "P0" or parent_p1_sev == "P0"
        parent_will_flip_p0 = (
            parent_verdict == "REJECTED"
            and parent_is_p0
            and parent_reason in ("noise_suppressed", "implausible_edge_case")
        )
        parent_will_flip_incremental = (
            incremental
            and parent_verdict == "REJECTED"
            and parent_reason == "out_of_incremental_scope"
            and (
                calibrated_parent_sev == "P0"
                or (
                    parent_p1 is not None
                    and is_incremental_contract_break_p1(
                        parent_p1, replace(parent, severity=calibrated_parent_sev)
                    )
                )
            )
        )
        if parent_verdict == "CONFIRMED" or parent_will_flip_p0 or parent_will_flip_incremental:
            expanded.append(
                Pass2Verdict(
                    temp_id=tid,
                    verdict="REJECTED",
                    severity="P0" if parent_will_flip_p0 else calibrated_parent_sev,
                    reason_code="duplicate",
                    rationale=f"[pre-cluster] 与代表候选 {canonical_id} 重叠，已自动归并。",
                    merged_into=canonical_id,
                )
            )
        else:
            alias_p1_sev = pass1_by_id[tid].severity.strip().upper() if tid in pass1_by_id else ""
            alias_reason = parent_reason or "duplicate"
            if (alias_p1_sev == "P0" or calibrated_parent_sev == "P0") and alias_reason in (
                "noise_suppressed",
                "implausible_edge_case",
            ):
                alias_reason = "duplicate"
            parent_merged = (parent.merged_into or "").strip() if parent_reason == "duplicate" else ""
            expanded.append(
                Pass2Verdict(
                    temp_id=tid,
                    verdict="REJECTED",
                    severity=calibrated_parent_sev,
                    reason_code=alias_reason,
                    rationale=f"[pre-cluster] 代表候选 {canonical_id} 已被拒绝（{parent_reason or 'rejected'}）。",
                    merged_into=canonical_id if parent_merged else None,
                )
            )
    return expanded


def is_incremental_contract_break_p1(p1: Pass1Finding, verdict: Pass2Verdict) -> bool:
    """Return True only when Pass 2 explicitly endorses an incremental-diff trigger symbol on a P1 outside_diff."""
    if verdict.severity.strip().upper() != "P1":
        return False
    if p1.diff_scope.strip().lower() != "outside_diff":
        return False
    source_sym = (verdict.trigger_source_symbol or "").strip()
    return bool(source_sym)


def apply_suggested_fix_refinement(finding: TrackedFinding, verdict: Pass2Verdict) -> None:
    """Apply Pass 2's optional fix text refinement and unsafe code-suggestion removal."""
    if isinstance(verdict.refined_suggested_fix, str) and verdict.refined_suggested_fix.strip():
        finding.suggested_fix = verdict.refined_suggested_fix.strip()
    if verdict.drop_suggested_fix_code:
        finding.suggested_fix_code = None


def _locations_overlap(
    file_a: str, start_a: int, end_a: int, file_b: str, start_b: int, end_b: int
) -> bool:
    if norm_dedup_file(file_a) != norm_dedup_file(file_b):
        return False
    sa, ea = _norm_bounds(start_a, end_a)
    sb, eb = _norm_bounds(start_b, end_b)
    return (sa == sb and ea == eb) or (sa > 0 and sb > 0 and sa <= eb and sb <= ea)


def _location_covered_by_finding(target: TrackedFinding, cand_file: str, cand_start: int, cand_end: int) -> bool:
    if _locations_overlap(cand_file, cand_start, cand_end, target.file, target.start_line, target.end_line):
        return True
    return any(
        _locations_overlap(cand_file, cand_start, cand_end, loc.file, loc.start_line, loc.end_line)
        for loc in target.related_locations
    )


def _attach_related_location(target: TrackedFinding, p1: Pass1Finding) -> bool:
    cand_start, cand_end = _norm_bounds(p1.start_line, p1.end_line)
    if _location_covered_by_finding(target, p1.file, cand_start, cand_end):
        return False
    target.related_locations.append(
        RelatedLocation(
            file=p1.file,
            start_line=cand_start,
            end_line=cand_end,
            temp_id=p1.temp_id,
        )
    )
    return True


def effective_candidate_fp(p1: Pass1Finding, verdict: Pass2Verdict) -> str:
    raw_fp = verdict.fp.strip() if isinstance(verdict.fp, str) else ""
    if raw_fp and "-->" not in raw_fp and not any(ch.isspace() for ch in raw_fp):
        return raw_fp
    symbol = p1.evidence_symbols[0] if p1.evidence_symbols else ""
    return compute_finding_fp(p1.file, symbol, p1.category, slugify_claim(p1.title or p1.claim))


def parse_related_locations_payload(raw_related: Any) -> list[RelatedLocation]:
    """Decode ``related_locations`` list from a finding metadata tag."""
    if not isinstance(raw_related, list):
        return []
    return [
        RelatedLocation(file=str(r["file"]), start_line=int(r["start_line"]), end_line=int(r["end_line"]))
        for r in raw_related
        if isinstance(r, dict) and r.get("file")
    ]


def merge_related_locations(
    existing: list[RelatedLocation], incoming: list[RelatedLocation]
) -> list[RelatedLocation]:
    """Deterministically merge and deduplicate ``related_locations`` by normalized coordinates."""
    if not incoming:
        return list(existing)
    by_key: dict[tuple[str, int, int], RelatedLocation] = {}
    for loc in (*existing, *incoming):
        s, e = _norm_bounds(loc.start_line, loc.end_line)
        key = (norm_dedup_file(loc.file), s, e)
        if key not in by_key:
            by_key[key] = RelatedLocation(file=loc.file, start_line=s, end_line=e, temp_id=loc.temp_id)
    return sorted(by_key.values(), key=lambda loc: (norm_dedup_file(loc.file), loc.start_line, loc.end_line, loc.temp_id or ""))


def _effective_severity(p1: Pass1Finding, out_v: Pass2Verdict) -> str:
    eff = out_v.severity.strip().upper()
    if eff in _VALID_SEVERITIES:
        return eff
    p1_sev = p1.severity.strip().upper()
    return p1_sev if p1_sev in _VALID_SEVERITIES else "P2"


def _elevate_severity(
    dest: TrackedFinding, sev: str, verdict_by_fid: dict[str, Pass2Verdict]
) -> None:
    if severity_rank(sev) < severity_rank(dest.severity):
        dest.severity = sev
        if (v := verdict_by_fid.get(dest.id)) is not None:
            v.severity = sev


def collect_merged_related_locations(
    validated_verdicts: list[Pass2Verdict],
    pass1_by_id: dict[str, Pass1Finding],
    confirmed_by_temp_id: dict[str, TrackedFinding],
    dedup_redirect: dict[str, str],
    *,
    cluster_aliases: dict[str, str] | None = None,
    auto_expanded_alias_ids: set[str] | None = None,
    existing_open_by_temp_id: dict[str, TrackedFinding] | None = None,
    existing_open_by_fp: dict[str, TrackedFinding] | None = None,
    existing_dismissed_fps: set[str] | None = None,
    existing_dismissed_by_temp_id: dict[str, TrackedFinding] | None = None,
    suppressed_temp_ids: dict[str, str] | set[str] | None = None,
    updated_findings: list[TrackedFinding] | None = None,
    next_id_num: int = 0,
    new_round: int = 1,
    strictness: int = 2,
) -> None:
    """Attach sibling locations from ``REJECTED + duplicate + merged_into`` verdicts deterministically."""
    merge_redirect: dict[str, str] = {}
    confirmed_verdict_by_fid: dict[str, Pass2Verdict] = {}
    merge_candidates: list[tuple[int, Pass2Verdict, Pass1Finding, str, str]] = []
    for idx, v in enumerate(validated_verdicts):
        if v.verdict == "CONFIRMED" and v.finding_id:
            confirmed_verdict_by_fid[v.finding_id] = v
        if v.verdict == "REJECTED" and v.reason_code == "duplicate" and (raw_t := (v.merged_into or "").strip()):
            merge_redirect[v.temp_id] = raw_t
            if (p1 := pass1_by_id.get(v.temp_id)) is not None:
                merge_candidates.append((idx, v, p1, raw_t, _effective_severity(p1, v)))

    auto_expanded_ids = auto_expanded_alias_ids or set()
    merge_candidates.sort(key=lambda item: (severity_rank(item[4]), item[1].temp_id in auto_expanded_ids, item[1].temp_id, item[0]))

    hist_by_tid = existing_open_by_temp_id or {}
    hist_by_fp = existing_open_by_fp or {}
    dismissed_fps = existing_dismissed_fps or set()
    dismissed_by_tid = existing_dismissed_by_temp_id or {}
    suppressed_map: dict[str, str] = (
        dict(suppressed_temp_ids)
        if isinstance(suppressed_temp_ids, dict)
        else {tid: "suppressed" for tid in (suppressed_temp_ids or set())}
    )
    promoted_by_anchor: dict[tuple[str, str], TrackedFinding] = {}
    touched_findings: list[TrackedFinding] = []

    def _resolve_target(raw_target: str) -> tuple[str, TrackedFinding | None, str]:
        cur = raw_target.strip()
        visited: set[str] = set()
        while cur and cur not in visited:
            visited.add(cur)
            if cur in confirmed_by_temp_id:
                return "confirmed", confirmed_by_temp_id[cur], cur
            if cur in hist_by_tid:
                return "historical", hist_by_tid[cur], cur
            if cur in dismissed_by_tid:
                return "suppressed_dismissed", dismissed_by_tid[cur], cur
            if cur in suppressed_map:
                reason = suppressed_map[cur]
                return ("suppressed_dismissed" if reason == "already_dismissed" else "suppressed"), None, cur
            cur = (dedup_redirect.get(cur) or (cluster_aliases or {}).get(cur) or merge_redirect.get(cur) or "").strip()
        return "missing", None, cur

    for _, out_v, p1, raw_target, eff_sev in merge_candidates:
        kind, target, resolved_tid = _resolve_target(raw_target)
        if kind == "missing":
            note = f"[merge guard] merged_into target '{raw_target}' is not a confirmed Pass 1 finding."
            out_v.rationale = f"{out_v.rationale.strip()} {note}".strip()
            continue

        cand_start, cand_end = _norm_bounds(p1.start_line, p1.end_line)
        if kind in ("confirmed", "historical") and target is not None:
            if _location_covered_by_finding(target, p1.file, cand_start, cand_end):
                if kind == "confirmed" and effective_candidate_fp(p1, out_v) not in dismissed_fps:
                    _elevate_severity(target, eff_sev, confirmed_verdict_by_fid)
                continue
        elif kind == "suppressed_dismissed":
            sup_p1 = pass1_by_id.get(resolved_tid)
            covered = (target is not None and _location_covered_by_finding(target, p1.file, cand_start, cand_end)) or (
                sup_p1 is not None and _locations_overlap(p1.file, cand_start, cand_end, sup_p1.file, sup_p1.start_line, sup_p1.end_line)
            )
            if covered:
                out_v.reason_code = "already_dismissed"
                out_v.fp = effective_candidate_fp(p1, out_v)
                continue

        cand_fp = effective_candidate_fp(p1, out_v)
        if cand_fp in dismissed_fps:
            out_v.reason_code = "already_dismissed"
            out_v.fp = cand_fp
            continue
        if cand_fp in hist_by_fp:
            out_v.fp = cand_fp
            continue
        if strictness >= 3 and eff_sev == "P2":
            out_v.reason_code = "below_strictness_threshold"
            out_v.rationale = (
                f"{out_v.rationale.strip()} [strictness=3] P2 finding suppressed under critical-only strictness."
            ).strip()
            continue

        if kind == "confirmed" and target is not None:
            if _attach_related_location(target, p1):
                _elevate_severity(target, eff_sev, confirmed_verdict_by_fid)
            continue

        cand_scope = p1.diff_scope.strip().lower()
        if kind == "historical" and target is not None and target.diff_scope.strip().lower() == "outside_diff" and cand_scope == "outside_diff":
            if _attach_related_location(target, p1):
                _elevate_severity(target, eff_sev, confirmed_verdict_by_fid)
                touched_findings.append(target)
            continue

        if out_v.temp_id in auto_expanded_ids:
            if kind == "suppressed_dismissed":
                out_v.reason_code, out_v.fp = "already_dismissed", cand_fp
            continue

        promo_anchor = target.id if (kind == "historical" and target is not None) else f"suppressed:{resolved_tid}"
        promo_key = (promo_anchor, cand_scope)
        if (existing_promoted := promoted_by_anchor.get(promo_key)) is not None:
            _attach_related_location(existing_promoted, p1)
            _elevate_severity(existing_promoted, eff_sev, confirmed_verdict_by_fid)
            continue

        cand_file, cand_cat = norm_dedup_file(p1.file), norm_dedup_category(p1.category)
        matched_confirmed = next(
            (
                conf for conf in confirmed_by_temp_id.values()
                if conf.fp == cand_fp or (
                    norm_dedup_file(conf.file) == cand_file
                    and norm_dedup_category(conf.category) == cand_cat
                    and abs(p1.start_line - conf.start_line) <= 5
                )
            ),
            None,
        )
        if matched_confirmed is not None:
            _attach_related_location(matched_confirmed, p1)
            _elevate_severity(matched_confirmed, eff_sev, confirmed_verdict_by_fid)
            continue

        if updated_findings is None:
            if kind == "historical" and target is not None and _attach_related_location(target, p1):
                _elevate_severity(target, eff_sev, confirmed_verdict_by_fid)
                touched_findings.append(target)
            continue

        next_id_num += 1
        finding_id = f"F-{next_id_num:03d}"
        out_v.verdict, out_v.severity, out_v.reason_code = "CONFIRMED", eff_sev, None
        out_v.finding_id, out_v.fp, out_v.merged_into = finding_id, cand_fp, None
        if kind == "historical" and target is not None:
            reason_note = f"[merge fallback] merged_into target '{raw_target}' matched historical open finding {target.id}; promoted non-overlapping sibling as {finding_id}."
        else:
            reason_note = f"[merge fallback] merged_into target '{raw_target}' was suppressed; promoted independent sibling as {finding_id}."
        out_v.rationale = f"{out_v.rationale.strip()} {reason_note}".strip()
        promoted = TrackedFinding(
            id=finding_id, fp=cand_fp, file=p1.file, start_line=p1.start_line, end_line=p1.end_line,
            severity=eff_sev, category=p1.category, title=p1.title, claim=p1.claim,
            diff_scope=p1.diff_scope, status="open", round_introduced=new_round,
            suggested_fix=p1.suggested_fix, suggested_fix_code=p1.suggested_fix_code,
        )
        apply_suggested_fix_refinement(promoted, out_v)
        confirmed_by_temp_id[out_v.temp_id] = promoted
        confirmed_verdict_by_fid[finding_id] = out_v
        promoted_by_anchor[promo_key] = promoted
        updated_findings.append(promoted)

    for finding in (*confirmed_by_temp_id.values(), *touched_findings):
        if finding.related_locations:
            finding.related_locations.sort(
                key=lambda loc: (norm_dedup_file(loc.file), loc.start_line, loc.end_line, loc.temp_id or "")
            )
