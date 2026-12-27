"""Tests for git commit file history collection and slicing graph helpers."""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from core.git_ops import read_commit_file_history
from core.slicer import build_slices
from core.slicing_graph import (
    build_clustering_adjacency,
    build_co_change_edges,
    merge_graph_edges,
    normalize_posix_path,
    partition_large_component,
)


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_empty_repo(repo: Path) -> None:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class ReadCommitFileHistoryTests(unittest.TestCase):
    def test_read_commit_file_history_reads_base_ref_and_skips_head_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_empty_repo(repo)
            _commit_files(repo, {"a.py": "a=1\n", "b.py": "b=1\n"}, "base commit 1")
            _commit_files(repo, {"c.py": "c=1\n", "d.py": "d=1\n"}, "base commit 2")
            base_sha = _commit_files(
                repo,
                {"e.py": "e=1\n", "f.py": "f=1\n"},
                "base commit 3",
            )

            _git(repo, "checkout", "-b", "pr-head")
            _commit_files(
                repo,
                {"poison_1.py": "p=1\n", "poison_2.py": "p=2\n"},
                "pr head commit",
            )

            history = read_commit_file_history(str(repo), ref=base_sha)
            self.assertEqual(
                history,
                [
                    ["e.py", "f.py"],
                    ["c.py", "d.py"],
                    ["a.py", "b.py"],
                ],
            )
            flattened = {path for files in history for path in files}
            self.assertNotIn("poison_1.py", flattened)
            self.assertNotIn("poison_2.py", flattened)

    def test_read_commit_file_history_skips_merges_single_file_and_megacommits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_empty_repo(repo)
            # Single-file commit (skipped: < 2 files)
            _commit_files(repo, {"single.py": "s=1\n"}, "single file commit")

            # Side branch with a single-file commit to build a real 2-parent merge commit
            _git(repo, "checkout", "-b", "side")
            _commit_files(repo, {"side_only.py": "side=1\n"}, "side single file")

            # Normal 2-file commit on main (kept)
            _git(repo, "checkout", "main")
            _commit_files(repo, {"alpha.py": "a=1\n", "beta.py": "b=1\n"}, "normal 2-file commit")

            # Merge commit touching multiple files (skipped by --no-merges)
            _git(repo, "merge", "--no-ff", "--no-commit", "side")
            (repo / "merge_extra_1.py").write_text("m=1\n", encoding="utf-8")
            (repo / "merge_extra_2.py").write_text("m=2\n", encoding="utf-8")
            _git(repo, "add", "merge_extra_1.py", "merge_extra_2.py")
            _git(repo, "commit", "-m", "merge side into main")

            # Megacommit with 6 files > max_files_per_commit=5 (skipped)
            _commit_files(
                repo,
                {f"bulk_{idx}.py": f"v={idx}\n" for idx in range(6)},
                "bulk formatting commit",
            )

            history = read_commit_file_history(str(repo), max_files_per_commit=5)
            self.assertEqual(history, [["alpha.py", "beta.py"]])

    def test_read_commit_file_history_non_git_dir_and_empty_repo_return_empty(self) -> None:
        with tempfile.TemporaryDirectory() as non_git_tmp, tempfile.TemporaryDirectory() as empty_repo_tmp:
            non_git_dir = Path(non_git_tmp)
            self.assertEqual(read_commit_file_history(str(non_git_dir)), [])

            empty_repo = Path(empty_repo_tmp)
            _init_empty_repo(empty_repo)
            self.assertEqual(read_commit_file_history(str(empty_repo)), [])

            _commit_files(empty_repo, {"a.py": "1\n", "b.py": "2\n"}, "first")
            self.assertEqual(
                read_commit_file_history(str(empty_repo), ref="0" * 40),
                [],
            )

    def test_read_commit_file_history_rejects_invalid_ref_flag_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_empty_repo(repo)
            with self.assertRaises(ValueError):
                read_commit_file_history(str(repo), ref="--exec=bad")

    def test_read_commit_file_history_validates_limits_and_respects_max_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_empty_repo(repo)
            _commit_files(repo, {"a.py": "1\n", "b.py": "1\n"}, "c1")
            _commit_files(repo, {"c.py": "1\n", "d.py": "1\n"}, "c2")

            with self.assertRaises(ValueError):
                read_commit_file_history(str(repo), max_commits=0)
            with self.assertRaises(ValueError):
                read_commit_file_history(str(repo), max_files_per_commit=1)

            self.assertEqual(read_commit_file_history(str(repo), max_commits=1), [["c.py", "d.py"]])

    def test_read_commit_file_history_isolates_ref_from_ambiguous_path_and_invalid_pathspec(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_empty_repo(repo)
            _commit_files(
                repo,
                {"README.md": "hello\n", "docs": "doc file\n", "a.py": "a=1\n"},
                "base commit",
            )
            # Create a branch with the exact same name as tracked file "docs".
            _git(repo, "branch", "docs")
            _commit_files(repo, {"head_only_1.py": "1\n", "head_only_2.py": "2\n"}, "head commit")

            # Branch "docs" must resolve unambiguously as a commit, not fail due to file "docs".
            docs_history = read_commit_file_history(str(repo), ref="docs")
            self.assertEqual(docs_history, [["README.md", "a.py", "docs"]])

            # Invalid ref matching an existing file path must NOT fall back to HEAD as a pathspec.
            self.assertEqual(read_commit_file_history(str(repo), ref="README.md"), [])


class SlicingGraphTests(unittest.TestCase):
    def test_normalize_posix_path_matches_slicer_semantics(self) -> None:
        self.assertEqual(normalize_posix_path("./a//./b/c.py"), "a/b/c.py")
        self.assertEqual(normalize_posix_path("dir/my file.py"), "dir/my file.py")
        self.assertEqual(normalize_posix_path("./pkg//sub/"), "pkg/sub/")
        self.assertEqual(normalize_posix_path(""), "")
        self.assertEqual(normalize_posix_path("."), "")
        self.assertEqual(normalize_posix_path("///./"), "")

    def test_co_change_edges_time_decay_threshold_cap_and_target_filter(self) -> None:
        commits: list[list[str]] = [
            ["./recent_b.py", "recent_a.py", "recent_a.py"],
            ["recent_a.py", "recent_b.py"],
            ["once_a.py", "once_b.py"],
            ["dup_only.py", "./dup_only.py"],
            ["noise_x.py", "noise_y.py"],
            ["noise_y.py", "noise_x.py"],
            [f"bulk_{i}.py" for i in range(51)],
            [f"bulk_{i}.py" for i in range(51)],
        ]
        # Push old pair back to indices 40 and 41 so time decay is pronounced.
        commits.extend([["pad_1.py", "pad_2.py"]] * 32)
        commits.extend([["old_a.py", "old_b.py"], ["old_a.py", "old_b.py"]])
        # Push very stale pair to indices 200 and 201 so weight falls below 0.05.
        commits.extend([["pad_3.py", "pad_4.py"]] * 158)
        commits.extend([["ancient_a.py", "ancient_b.py"], ["ancient_a.py", "ancient_b.py"]])

        targets = {"recent_a.py", "recent_b.py", "old_a.py", "old_b.py", "ancient_a.py", "ancient_b.py", "bulk_0.py", "bulk_1.py", "once_a.py", "once_b.py", "dup_only.py"}
        edges = build_co_change_edges(commits, target_files=targets)
        by_pair = {(e["source_file"], e["target_file"]): e for e in edges}

        self.assertIn(("recent_a.py", "recent_b.py"), by_pair)
        self.assertIn(("old_a.py", "old_b.py"), by_pair)
        self.assertNotIn(("once_a.py", "once_b.py"), by_pair)
        self.assertNotIn(("dup_only.py", "dup_only.py"), by_pair)
        self.assertNotIn(("noise_x.py", "noise_y.py"), by_pair)
        self.assertNotIn(("bulk_0.py", "bulk_1.py"), by_pair)
        self.assertNotIn(("ancient_a.py", "ancient_b.py"), by_pair)

        recent = by_pair[("recent_a.py", "recent_b.py")]
        old = by_pair[("old_a.py", "old_b.py")]
        self.assertEqual(recent["relation"], "CO_CHANGE")
        self.assertEqual(old["relation"], "CO_CHANGE")
        self.assertGreater(recent["weight"], old["weight"])
        self.assertLessEqual(recent["weight"], 1.2)
        self.assertLessEqual(old["weight"], 1.2)
        self.assertGreaterEqual(old["weight"], 0.05)

        expected_order = sorted(
            edges,
            key=lambda e: (-e["weight"], e["source_file"], e["target_file"]),
        )
        self.assertEqual(edges, expected_order)

        # Verify explicit max_weight cap strictly applies.
        capped = build_co_change_edges(
            [["a.py", "b.py"]] * 6,
            max_weight=0.4,
        )
        self.assertEqual(len(capped), 1)
        self.assertLessEqual(capped[0]["weight"], 0.4)

    def test_merge_graph_edges_preserves_static_and_does_not_mutate_inputs(self) -> None:
        static_edges: list[dict[str, Any]] = [
            {"source_file": "a.py", "target_file": "b.py", "relation": "CALLS", "weight": 2.0}
        ]
        co_change_edges: list[dict[str, Any]] = [
            {"source_file": "a.py", "target_file": "c.py", "relation": "CO_CHANGE", "weight": 0.6}
        ]
        merged = merge_graph_edges(static_edges, co_change_edges)

        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["relation"], "CALLS")
        self.assertEqual(merged[1]["relation"], "CO_CHANGE")

        merged.append({"source_file": "x.py", "target_file": "y.py", "relation": "TEST", "weight": 1.0})
        merged[0]["weight"] = 999.0
        self.assertEqual(len(static_edges), 1)
        self.assertEqual(static_edges[0]["weight"], 2.0)
        self.assertEqual(len(co_change_edges), 1)

    def test_merge_graph_edges_remaps_co_change_renames_and_drops_self_loops(self) -> None:
        static_edges: list[dict[str, Any]] = [
            {"source_file": "old.py", "target_file": "keep.py", "relation": "CALLS", "weight": 2.0}
        ]
        co_change_edges: list[dict[str, Any]] = [
            {
                "source_file": "old.py",
                "target_file": "partner.py",
                "relation": "CO_CHANGE",
                "weight": 0.8,
            },
            {
                "source_file": "old.py",
                "target_file": "new.py",
                "relation": "CO_CHANGE",
                "weight": 0.7,
            },
            {
                "source_file": "swap_a.py",
                "target_file": "swap_b.py",
                "relation": "CO_CHANGE",
                "weight": 0.6,
            },
        ]
        snapshot = [dict(edge) for edge in co_change_edges]
        merged = merge_graph_edges(
            static_edges,
            co_change_edges,
            co_change_rename_map={
                "old.py": "new.py",
                "swap_a.py": "swap_b.py",
                "swap_b.py": "swap_a.py",
            },
        )
        # Static edges are untouched; co-change edges remap in a single pass and drop self-loops.
        self.assertEqual(merged[0], static_edges[0])
        self.assertEqual(
            merged[1:],
            [
                {
                    "source_file": "new.py",
                    "target_file": "partner.py",
                    "relation": "CO_CHANGE",
                    "weight": 0.8,
                },
                {
                    "source_file": "swap_b.py",
                    "target_file": "swap_a.py",
                    "relation": "CO_CHANGE",
                    "weight": 0.6,
                },
            ],
        )
        self.assertEqual(co_change_edges, snapshot)

    def test_merge_graph_edges_skips_non_dict_entries_and_build_slices_succeeds(self) -> None:
        valid_static = {
            "source_file": "a.py",
            "target_file": "b.py",
            "relation": "CALLS",
            "weight": 2.0,
        }
        valid_co_change = {
            "source_file": "a.py",
            "target_file": "c.py",
            "relation": "CO_CHANGE",
            "weight": 0.6,
        }
        dirty_static: list[Any] = [None, "bad", 123, [("a", "b")], valid_static]
        dirty_co_change: list[Any] = [valid_co_change, "bad_co", None]

        merged = merge_graph_edges(dirty_static, dirty_co_change)
        self.assertEqual(merged, [valid_static, valid_co_change])

        diff_text = "\n".join(
            [
                "diff --git a/a.py b/a.py",
                "--- a/a.py",
                "+++ b/a.py",
                "@@ -1,1 +1,1 @@",
                "-a = 1",
                "+a = 2",
                "diff --git a/b.py b/b.py",
                "--- a/b.py",
                "+++ b/b.py",
                "@@ -1,1 +1,1 @@",
                "-b = 1",
                "+b = 2",
                "diff --git a/c.py b/c.py",
                "--- a/c.py",
                "+++ b/c.py",
                "@@ -1,1 +1,1 @@",
                "-c = 1",
                "+c = 2",
                "",
            ]
        )
        manifest = build_slices(
            diff_text,
            dirty_static,
            None,
            [],
            co_change_edges=[valid_co_change],
        )
        self.assertEqual(len(manifest.slices), 1)
        self.assertEqual(sorted(manifest.slices[0].files), ["a.py", "b.py", "c.py"])

    def test_clustering_adjacency_adds_two_hop_virtual_edge_with_hub_damping(self) -> None:
        hub_files = [f"hub_client_{i}.py" for i in range(10)]
        boundary_files = [f"bnd_client_{i}.py" for i in range(8)]
        normalized_edges: list[dict[str, Any]] = [
            {"source_file": "a.py", "target_file": "ext_c.py", "relation": "CALLS", "weight": 2.0},
            {"source_file": "b.py", "target_file": "ext_c.py", "relation": "IMPORTS", "weight": 1.5},
            {"source_file": "a.py", "target_file": "a.py", "relation": "CALLS", "weight": 5.0},
            {"source_file": "a.py", "target_file": "b.py", "relation": "CALLS", "weight": 0.0},
        ]
        for hf in hub_files:
            normalized_edges.append(
                {"source_file": hf, "target_file": "core/logger.py", "relation": "IMPORTS", "weight": 1.0}
            )
        for bf in boundary_files:
            normalized_edges.append(
                {"source_file": bf, "target_file": "core/boundary.py", "relation": "IMPORTS", "weight": 1.0}
            )
        snapshot = [dict(edge) for edge in normalized_edges]

        reviewable = {"a.py", "b.py", *hub_files, *boundary_files}
        adj = build_clustering_adjacency(
            normalized_edges,
            reviewable,
            two_hop_decay=0.5,
            max_hub_degree=8,
        )

        # Input normalized_edges must remain untouched (no 2-hop virtual edges injected).
        self.assertEqual(normalized_edges, snapshot)

        expected_ab = (0.5 / math.log2(3.0)) * min(2.0, 1.5)
        self.assertAlmostEqual(adj["a.py"]["b.py"], expected_ab, places=12)
        self.assertAlmostEqual(adj["b.py"]["a.py"], expected_ab, places=12)

        # Degree-10 hub core/logger.py must produce zero virtual edges.
        for hf in hub_files:
            self.assertNotIn(hf, adj)

        # Degree-8 boundary hub (== max_hub_degree) still produces damped virtual edges.
        expected_bnd = (0.5 / math.log2(9.0)) * 1.0
        self.assertAlmostEqual(adj["bnd_client_0.py"]["bnd_client_1.py"], expected_bnd, places=12)
        self.assertAlmostEqual(adj["bnd_client_1.py"]["bnd_client_0.py"], expected_bnd, places=12)

    def test_partition_large_component_splits_two_cliques_along_weak_bridge(self) -> None:
        clique_a = [f"pkg_a/f{i}.py" for i in range(6)]
        clique_b = [f"pkg_b/f{i}.py" for i in range(6)]
        nodes = clique_a + clique_b

        edges: list[tuple[str, str, float]] = []
        for clique in (clique_a, clique_b):
            for i in range(len(clique)):
                for j in range(i + 1, len(clique)):
                    edges.append((clique[i], clique[j], 5.0))
        edges.append((clique_a[-1], clique_b[0], 0.5))

        def _make_adj(edge_list: list[tuple[str, str, float]]) -> dict[str, dict[str, float]]:
            adj: dict[str, dict[str, float]] = {}
            for src, dst, w in edge_list:
                adj.setdefault(src, {})[dst] = w
                adj.setdefault(dst, {})[src] = w
            return adj

        baseline = partition_large_component(nodes, _make_adj(edges), max_files=10)
        self.assertEqual(baseline, [clique_a, clique_b])

        for shift in range(1, len(nodes), 2):
            rotated_nodes = nodes[shift:] + nodes[:shift]
            edge_shift = shift % len(edges)
            rotated_edges = edges[edge_shift:] + edges[:edge_shift]
            if shift % 4 == 3:
                rotated_nodes = list(reversed(rotated_nodes))
                rotated_edges = [(dst, src, w) for src, dst, w in reversed(rotated_edges)]
            result = partition_large_component(
                rotated_nodes,
                _make_adj(rotated_edges),
                max_files=10,
            )
            self.assertEqual(result, [clique_a, clique_b])

    def test_partition_large_component_handles_dense_clique_and_zero_weight_safely(self) -> None:
        nodes = [f"m/file_{i:02d}.py" for i in range(15)]

        # Zero-weight / edgeless component.
        empty_result = partition_large_component(nodes, {}, max_files=10)
        flattened_empty = [n for group in empty_result for n in group]
        self.assertEqual(len(flattened_empty), len(nodes))
        self.assertEqual(set(flattened_empty), set(nodes))

        # Fully connected 15-file clique.
        clique_adj: dict[str, dict[str, float]] = {n: {} for n in nodes}
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                clique_adj[nodes[i]][nodes[j]] = 2.0
                clique_adj[nodes[j]][nodes[i]] = 2.0

        clique_result = partition_large_component(nodes, clique_adj, max_files=10)
        flattened_clique = [n for group in clique_result for n in group]
        self.assertEqual(len(flattened_clique), len(nodes))
        self.assertEqual(set(flattened_clique), set(nodes))

        # Small component <= max_files and empty component.
        self.assertEqual(partition_large_component(["b.py", "a.py"], {}, max_files=10), [["a.py", "b.py"]])
        self.assertEqual(partition_large_component([], {}, max_files=10), [])

    def test_partition_large_component_force_splits_small_component_when_enabled(self) -> None:
        clique_a = [f"pkg_a/f{i}.py" for i in range(3)]
        clique_b = [f"pkg_b/f{i}.py" for i in range(3)]
        nodes = clique_a + clique_b
        adj: dict[str, dict[str, float]] = {n: {} for n in nodes}
        for clique in (clique_a, clique_b):
            for i in range(len(clique)):
                for j in range(i + 1, len(clique)):
                    adj[clique[i]][clique[j]] = 5.0
                    adj[clique[j]][clique[i]] = 5.0
        adj[clique_a[-1]][clique_b[0]] = 0.5
        adj[clique_b[0]][clique_a[-1]] = 0.5

        self.assertEqual(partition_large_component(nodes, adj, max_files=10), [nodes])
        self.assertEqual(
            partition_large_component(nodes, adj, max_files=10, force=True),
            [clique_a, clique_b],
        )
        self.assertEqual(
            partition_large_component(["solo.py"], {}, max_files=10, force=True),
            [["solo.py"]],
        )
        self.assertEqual(
            partition_large_component([], {}, max_files=10, force=True),
            [],
        )


if __name__ == "__main__":
    unittest.main()
