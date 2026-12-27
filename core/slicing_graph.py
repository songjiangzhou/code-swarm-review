"""Pure L2 graph algorithms for co-change fusion, 2-hop damping, and communities."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

_MIN_CO_CHANGE_WEIGHT = 0.05
_MODULARITY_EPS = 1e-12


def normalize_posix_path(path: str) -> str:
    """Normalize a repository-relative POSIX path without altering interior spaces."""
    trailing_slash = path.endswith("/")
    parts = [segment for segment in path.split("/") if segment and segment != "."]
    if not parts:
        return ""
    norm = "/".join(parts)
    if trailing_slash:
        norm += "/"
    return norm


def build_co_change_edges(
    commit_files: list[list[str]],
    *,
    target_files: set[str] | None = None,
    decay_rate: float = 0.015,
    min_co_changes: int = 2,
    max_weight: float = 1.2,
    max_files_per_commit: int = 50,
) -> list[dict[str, Any]]:
    """Build time-decayed, Jaccard-normalized ``CO_CHANGE`` edges from commit history.

    ``commit_files`` must be ordered newest-first. Each commit is deduplicated and
    normalized; commits touching fewer than 2 or more than ``max_files_per_commit``
    files are skipped. When ``target_files`` is provided, only edges touching at
    least one target file are emitted while full commit frequencies are preserved
    for Jaccard normalization.
    """
    if not math.isfinite(decay_rate) or decay_rate < 0.0:
        raise ValueError(f"decay_rate must be finite and >= 0, got {decay_rate!r}")
    if isinstance(min_co_changes, bool) or min_co_changes < 1:
        raise ValueError(f"min_co_changes must be an int >= 1, got {min_co_changes!r}")
    if not math.isfinite(max_weight) or max_weight < 0.0:
        raise ValueError(f"max_weight must be finite and >= 0, got {max_weight!r}")
    if isinstance(max_files_per_commit, bool) or max_files_per_commit < 2:
        raise ValueError(f"max_files_per_commit must be an int >= 2, got {max_files_per_commit!r}")

    normalized_targets = (
        {norm for raw in target_files if (norm := normalize_posix_path(raw))}
        if target_files is not None
        else None
    )

    file_freq: dict[str, int] = defaultdict(int)
    pair_count: dict[tuple[str, str], int] = defaultdict(int)
    pair_weight: dict[tuple[str, str], float] = defaultdict(float)

    for idx, raw_commit in enumerate(commit_files):
        files = sorted({norm for raw in raw_commit if (norm := normalize_posix_path(raw))})
        if len(files) < 2 or len(files) > max_files_per_commit:
            continue

        decay = math.exp(-decay_rate * idx)
        for path in files:
            file_freq[path] += 1

        for i, src in enumerate(files):
            for dst in files[i + 1 :]:
                if (
                    normalized_targets is not None
                    and src not in normalized_targets
                    and dst not in normalized_targets
                ):
                    continue
                pair = (src, dst)
                pair_count[pair] += 1
                pair_weight[pair] += decay

    edges: list[dict[str, Any]] = []
    for pair in sorted(pair_count):
        count = pair_count[pair]
        if count < min_co_changes:
            continue
        src, dst = pair
        pw = pair_weight[pair]
        denom = file_freq[src] + file_freq[dst] - pw
        if denom <= 0.0:
            continue
        jaccard = pw / denom
        support = 0.5 + 0.5 * min(1.0, count / 5.0)
        raw_weight = min(max_weight, jaccard * support)
        weight = round(raw_weight, 4)
        if weight > max_weight:
            weight = max_weight
        if weight < _MIN_CO_CHANGE_WEIGHT:
            continue
        edges.append({"source_file": src, "target_file": dst, "relation": "CO_CHANGE", "weight": weight})

    edges.sort(key=lambda e: (-e["weight"], e["source_file"], e["target_file"]))
    return edges


def merge_graph_edges(
    static_edges: list[dict[str, Any]],
    co_change_edges: list[dict[str, Any]],
    *,
    co_change_rename_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return a new edge list with static edges first and co-change edges after.

    When ``co_change_rename_map`` is given, ``co_change_edges`` endpoints matching
    renamed ``old_path`` keys are remapped in a single pass to their new path,
    dropping any self-loop created by remapping.
    """
    merged = [dict(edge) for edge in static_edges if isinstance(edge, dict)]
    norm_map = (
        {
            norm_old: norm_new
            for raw_old, raw_new in co_change_rename_map.items()
            if (norm_old := normalize_posix_path(raw_old))
            and (norm_new := normalize_posix_path(raw_new))
            and norm_old != norm_new
        }
        if co_change_rename_map
        else {}
    )
    for edge in co_change_edges:
        if not isinstance(edge, dict):
            continue
        item = dict(edge)
        if norm_map:
            src_raw = item.get("source_file")
            dst_raw = item.get("target_file")
            if isinstance(src_raw, str) and isinstance(dst_raw, str):
                src = normalize_posix_path(src_raw)
                dst = normalize_posix_path(dst_raw)
                mapped_src = norm_map.get(src, src)
                mapped_dst = norm_map.get(dst, dst)
                if mapped_src == mapped_dst:
                    continue
                item["source_file"] = mapped_src
                item["target_file"] = mapped_dst
        merged.append(item)
    return merged


def build_clustering_adjacency(
    normalized_edges: list[dict[str, Any]],
    reviewable_files: set[str],
    *,
    two_hop_decay: float = 0.5,
    max_hub_degree: int = 8,
) -> dict[str, dict[str, float]]:
    """Build symmetric adjacency with hub-damped 2-hop virtual edges for clustering.

    Virtual edges via shared external neighbors exist only in the returned map;
    ``normalized_edges`` is never mutated. External nodes with reviewable degree
    outside ``[2, max_hub_degree]`` produce no virtual edges.
    """
    if not math.isfinite(two_hop_decay) or two_hop_decay < 0.0:
        raise ValueError(f"two_hop_decay must be finite and >= 0, got {two_hop_decay!r}")
    if isinstance(max_hub_degree, bool) or max_hub_degree < 0:
        raise ValueError(f"max_hub_degree must be an int >= 0, got {max_hub_degree!r}")

    adj: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    ext_links: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

    for edge in normalized_edges:
        src = edge["source_file"]
        dst = edge["target_file"]
        weight = float(edge["weight"])
        if src == dst or not math.isfinite(weight) or weight <= 0.0:
            continue
        src_in = src in reviewable_files
        dst_in = dst in reviewable_files
        if src_in and dst_in:
            adj[src][dst] += weight
            adj[dst][src] += weight
        elif src_in:
            ext_links[dst][src] += weight
        elif dst_in:
            ext_links[src][dst] += weight

    if two_hop_decay > 0.0 and max_hub_degree >= 2:
        for ext in sorted(ext_links):
            linked = ext_links[ext]
            deg = len(linked)
            if deg < 2 or deg > max_hub_degree:
                continue
            damping = two_hop_decay / math.log2(deg + 1.0)
            nodes = sorted(linked)
            for i in range(len(nodes)):
                a = nodes[i]
                wa = linked[a]
                for j in range(i + 1, len(nodes)):
                    b = nodes[j]
                    virtual_w = min(wa, linked[b]) * damping
                    if virtual_w > 0.0:
                        adj[a][b] += virtual_w
                        adj[b][a] += virtual_w

    return {
        node: {nbr: adj[node][nbr] for nbr in sorted(adj[node])}
        for node in sorted(adj)
    }


def partition_large_component(
    comp: list[str],
    adjacency: dict[str, dict[str, float]],
    *,
    max_files: int,
    max_passes: int = 20,
    force: bool = False,
) -> list[list[str]]:
    """Deterministically partition a large component via weighted modularity moves.

    Uses Louvain Phase 1 greedy node-move refinement with exact Newman-Girvan
    modularity gain comparisons and smallest-canonical-member tie-breaking.
    Communities are returned sorted by ``(-internal_weight, members)``.
    """
    if isinstance(max_files, bool) or max_files < 1:
        raise ValueError(f"max_files must be an int >= 1, got {max_files!r}")
    if isinstance(max_passes, bool) or max_passes < 1:
        raise ValueError(f"max_passes must be an int >= 1, got {max_passes!r}")

    nodes = sorted(set(comp))
    if not nodes:
        return []
    if len(nodes) == 1 or (not force and len(nodes) <= max_files):
        return [nodes]

    node_set = set(nodes)
    neighbors: dict[str, dict[str, float]] = {}
    strength: dict[str, float] = {}
    for node in nodes:
        raw_nbrs = adjacency.get(node, {})
        filtered = {
            nbr: float(raw_nbrs[nbr])
            for nbr in sorted(raw_nbrs)
            if nbr in node_set
            and nbr != node
            and math.isfinite(float(raw_nbrs[nbr]))
            and float(raw_nbrs[nbr]) > 0.0
        }
        neighbors[node] = filtered
        strength[node] = sum(filtered.values())

    m2 = sum(strength.values())
    if m2 <= 0.0:
        return [[node] for node in nodes]

    comm: dict[str, int] = {node: idx for idx, node in enumerate(nodes)}
    members: dict[int, set[str]] = {idx: {node} for idx, node in enumerate(nodes)}
    canon: dict[int, str] = {idx: node for idx, node in enumerate(nodes)}
    sigma_tot: dict[int, float] = {idx: strength[node] for idx, node in enumerate(nodes)}

    for _ in range(max_passes):
        moved = False
        for node in nodes:
            k_u = strength[node]
            if k_u <= 0.0:
                continue
            src_cid = comm[node]
            k_in: dict[int, float] = defaultdict(float)
            for nbr, weight in neighbors[node].items():
                k_in[comm[nbr]] += weight

            src_gain = k_in.get(src_cid, 0.0) - (k_u * (sigma_tot[src_cid] - k_u)) / m2
            improving: list[tuple[float, int]] = []
            for cid in sorted(k_in):
                if cid == src_cid:
                    continue
                gain = k_in[cid] - (k_u * sigma_tot[cid]) / m2
                if gain > src_gain + _MODULARITY_EPS:
                    improving.append((gain, cid))

            if not improving:
                continue

            max_gain = max(gain for gain, _ in improving)
            best_cid = min(
                (cid for gain, cid in improving if max_gain - gain <= _MODULARITY_EPS),
                key=lambda cid: canon[cid],
            )

            comm[node] = best_cid
            sigma_tot[src_cid] -= k_u
            sigma_tot[best_cid] += k_u
            members[src_cid].remove(node)
            if not members[src_cid]:
                del members[src_cid]
                del canon[src_cid]
                del sigma_tot[src_cid]
            elif node == canon[src_cid]:
                canon[src_cid] = min(members[src_cid])

            members[best_cid].add(node)
            if node < canon[best_cid]:
                canon[best_cid] = node
            moved = True

        if not moved:
            break

    communities: list[tuple[float, list[str]]] = []
    for cid in sorted(members):
        c_members = sorted(members[cid])
        c_set = set(c_members)
        internal_weight = 0.0
        for u in c_members:
            for v, weight in neighbors[u].items():
                if v in c_set and u < v:
                    internal_weight += weight
        communities.append((internal_weight, c_members))

    communities.sort(key=lambda item: (-item[0], item[1]))
    return [c_members for _, c_members in communities]
