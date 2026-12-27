import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.config import DEFAULT_IGNORE_PATTERNS
from core.models import SliceManifest
from core.slicer import build_slices, parse_unified_diff


def _make_edit_diff(path: str, added: int, deleted: int = 0, start: int = 1) -> str:
    old_count = deleted
    new_count = added
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        f"@@ -{start},{old_count} +{start},{new_count} @@",
    ]
    for i in range(deleted):
        lines.append(f"-old_{i}")
    for i in range(added):
        lines.append(f"+new_{i}")
    return "\n".join(lines) + "\n"


def _make_new_file_diff(path: str, line_count: int) -> str:
    lines = [
        f"diff --git a/{path} b/{path}",
        "new file mode 100644",
        "index 0000000..1111111",
        "--- /dev/null",
        f"+++ b/{path}",
        f"@@ -0,0 +1,{line_count} @@",
    ]
    for i in range(1, line_count + 1):
        lines.append(f"+line_{i}")
    return "\n".join(lines) + "\n"


def _make_multi_hunk_diff(path: str, hunk_sizes: list[int], gap: int = 50) -> str:
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
    ]
    cursor = 1
    for idx, size in enumerate(hunk_sizes):
        lines.append(f"@@ -{cursor},0 +{cursor},{size} @@ def section_{idx}()")
        for i in range(size):
            lines.append(f"+hunk{idx}_line{i}")
        cursor += size + gap
    return "\n".join(lines) + "\n"


class TestParseUnifiedDiff(unittest.TestCase):
    def test_parse_normal_new_deleted_renamed_binary_and_omitted_counts(self):
        diff = "\r\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "index 1111111..2222222 100644",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1,3 @@ def run():",
                "-old_val",
                "+new_val_1",
                "+---",
                "++++",
                "\\ No newline at end of file",
                "diff --git a/src/new_mod.py b/src/new_mod.py",
                "new file mode 100644",
                "--- /dev/null",
                "+++ b/src/new_mod.py",
                "@@ -0,0 +1,2 @@",
                "+a = 1",
                "+b = 2",
                "diff --git a/src/old_mod.py b/src/old_mod.py",
                "deleted file mode 100644",
                "--- a/src/old_mod.py",
                "+++ /dev/null",
                "@@ -1,2 +0,0 @@",
                "-x = 1",
                "-y = 2",
                "diff --git a/src/before.py b/src/after.py",
                "similarity index 95%",
                "rename from src/before.py",
                "rename to src/after.py",
                "--- a/src/before.py",
                "+++ b/src/after.py",
                "@@ -1,2 +1,2 @@",
                " keep",
                "-old",
                "+new",
                "diff --git a/src/pure_old.py b/src/pure_new.py",
                "similarity index 100%",
                "rename from src/pure_old.py",
                "rename to src/pure_new.py",
                "diff --git a/assets/logo.png b/assets/logo.png",
                "new file mode 100644",
                "Binary files /dev/null and b/assets/logo.png differ",
                "diff --git a/assets/icon.bin b/assets/icon.bin",
                "GIT binary patch",
                "literal 4",
                "LcmZQ%",
                "",
            ]
        )
        parsed = parse_unified_diff(diff)
        by_path = {f.path: f for f in parsed}

        self.assertEqual(len(parsed), 7)

        app = by_path["src/app.py"]
        self.assertFalse(app.is_binary)
        self.assertFalse(app.is_rename)
        self.assertIsNone(app.old_path)
        self.assertEqual(len(app.hunks), 1)
        hunk = app.hunks[0]
        self.assertEqual(hunk.old_start, 1)
        self.assertEqual(hunk.old_count, 1)
        self.assertEqual(hunk.new_start, 1)
        self.assertEqual(hunk.new_count, 3)
        # 1 deletion + 3 additions (including +--- and ++++)
        self.assertEqual(hunk.diff_lines, 4)
        self.assertEqual(app.diff_lines, 4)
        self.assertIn("\\ No newline at end of file", hunk.lines)

        new_mod = by_path["src/new_mod.py"]
        self.assertFalse(new_mod.is_binary)
        self.assertFalse(new_mod.is_rename)
        self.assertIsNone(new_mod.old_path)
        self.assertEqual(new_mod.hunks[0].old_count, 0)
        self.assertEqual(new_mod.hunks[0].new_start, 1)
        self.assertEqual(new_mod.hunks[0].new_count, 2)
        self.assertEqual(new_mod.diff_lines, 2)

        old_mod = by_path["src/old_mod.py"]
        self.assertFalse(old_mod.is_binary)
        self.assertFalse(old_mod.is_rename)
        self.assertEqual(old_mod.hunks[0].old_count, 2)
        self.assertEqual(old_mod.hunks[0].new_count, 0)
        self.assertEqual(old_mod.diff_lines, 2)

        renamed = by_path["src/after.py"]
        self.assertTrue(renamed.is_rename)
        self.assertEqual(renamed.old_path, "src/before.py")
        self.assertEqual(renamed.diff_lines, 2)

        pure_rename = by_path["src/pure_new.py"]
        self.assertTrue(pure_rename.is_rename)
        self.assertEqual(pure_rename.old_path, "src/pure_old.py")
        self.assertEqual(pure_rename.hunks, [])
        self.assertEqual(pure_rename.diff_lines, 0)

        self.assertTrue(by_path["assets/logo.png"].is_binary)
        self.assertEqual(by_path["assets/logo.png"].diff_lines, 0)
        self.assertTrue(by_path["assets/icon.bin"].is_binary)
        self.assertEqual(by_path["assets/icon.bin"].diff_lines, 0)

    def test_parse_hunk_body_deleting_double_dash_not_confused_for_header(self):
        diff = "\n".join(
            [
                "diff --git a/docs/note.md b/docs/note.md",
                "--- a/docs/note.md",
                "+++ b/docs/note.md",
                "@@ -1,3 +1,2 @@",
                "--- a literal hr line",
                "---",
                "+++ literal pluses",
                " kept",
                "++ kept_plus",
            ]
        ) + "\n"
        # First 3 lines are 2 deletions and 1 addition; old_count=3 (2 del + 1 ctx), new_count=2 (1 add + 1 ctx)
        parsed = parse_unified_diff(diff)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].diff_lines, 4)
        self.assertEqual(parsed[0].hunks[0].diff_lines, 4)

    def test_parse_quoted_and_space_paths(self):
        diff = "\n".join(
            [
                'diff --git "a/dir with spaces/file one.py" "b/dir with spaces/file one.py"',
                '--- "a/dir with spaces/file one.py"',
                '+++ "b/dir with spaces/file one.py"',
                "@@ -1,1 +1,1 @@",
                "-a = 1",
                "+a = 2",
            ]
        ) + "\n"
        parsed = parse_unified_diff(diff)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].path, "dir with spaces/file one.py")
        self.assertEqual(parsed[0].diff_lines, 2)

    def test_parse_plain_unified_diff_new_file_and_unquoted_spaces(self):
        plain_new = "\n".join(
            [
                "--- /dev/null",
                "+++ b/src/plain_new.py",
                "@@ -0,0 +1,2 @@",
                "+x = 1",
                "+y = 2",
            ]
        ) + "\n"
        parsed_plain = parse_unified_diff(plain_new)
        self.assertEqual(len(parsed_plain), 1)
        self.assertEqual(parsed_plain[0].path, "src/plain_new.py")
        self.assertEqual(parsed_plain[0].diff_lines, 2)

        unquoted_spaces = "\n".join(
            [
                "diff --git a/old name.py b/new name.py",
                "similarity index 100%",
                "rename from old name.py",
                "rename to new name.py",
            ]
        ) + "\n"
        parsed_spaces = parse_unified_diff(unquoted_spaces)
        self.assertEqual(len(parsed_spaces), 1)
        self.assertTrue(parsed_spaces[0].is_rename)
        self.assertEqual(parsed_spaces[0].old_path, "old name.py")
        self.assertEqual(parsed_spaces[0].path, "new name.py")
        self.assertEqual(parsed_spaces[0].diff_lines, 0)

    def test_parse_multi_file_plain_unified_diff_preserves_all_files(self):
        multi_plain = "\n".join(
            [
                "--- a/src/first.py",
                "+++ b/src/first.py",
                "@@ -1,1 +1,1 @@",
                "-old = 1",
                "+new = 1",
                "--- /dev/null",
                "+++ b/src/second_new.py",
                "@@ -0,0 +1,2 @@",
                "+a = 1",
                "+b = 2",
                "--- a/src/third.py",
                "+++ /dev/null",
                "@@ -1,1 +0,0 @@",
                "-gone = True",
            ]
        ) + "\n"
        parsed = parse_unified_diff(multi_plain)
        self.assertEqual(
            [f.path for f in parsed],
            ["src/first.py", "src/second_new.py", "src/third.py"],
        )
        self.assertEqual([f.diff_lines for f in parsed], [2, 2, 1])
        self.assertEqual([len(f.hunks) for f in parsed], [1, 1, 1])
        self.assertEqual(parsed[0].hunks[0].new_start, 1)
        self.assertEqual(parsed[1].hunks[0].new_start, 1)
        self.assertEqual(parsed[1].hunks[0].new_count, 2)
        self.assertEqual(parsed[2].hunks[0].old_start, 1)
        self.assertEqual(parsed[2].hunks[0].new_count, 0)

    def test_parse_preserves_unicode_and_control_line_separators_inside_hunk(self):
        diff = (
            "diff --git a/src/sep.py b/src/sep.py\n"
            "--- a/src/sep.py\n"
            "+++ b/src/sep.py\n"
            "@@ -1,2 +1,4 @@\n"
            "-old\n"
            "+line_with_formfeed\fafter_ff\n"
            "+line_with_u2028\u2028after_ls\n"
            "+line_with_u2029\u2029after_ps\n"
            " keep\x85same_line\n"
        )
        parsed = parse_unified_diff(diff)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].diff_lines, 4)
        self.assertEqual(
            parsed[0].hunks[0].lines,
            [
                "-old",
                "+line_with_formfeed\fafter_ff",
                "+line_with_u2028\u2028after_ls",
                "+line_with_u2029\u2029after_ps",
                " keep\x85same_line",
            ],
        )

    def test_parse_mixed_quoted_and_unquoted_paths_with_spaces(self):
        diff = "\n".join(
            [
                'diff --git "a/caf\\303\\251.py" b/dir with spaces/new.py',
                'Binary files "a/caf\\303\\251.py" and b/dir with spaces/new.py differ',
                'diff --git a/dir with spaces/old.py "b/caf\\303\\251.py"',
                'Binary files a/dir with spaces/old.py and "b/caf\\303\\251.py" differ',
            ]
        ) + "\n"
        parsed = parse_unified_diff(diff)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].path, "dir with spaces/new.py")
        self.assertTrue(parsed[0].is_binary)
        self.assertEqual(parsed[1].path, "café.py")
        self.assertTrue(parsed[1].is_binary)


class TestBuildSlices(unittest.TestCase):
    def test_hard_invariants_max_15_files_and_under_hard_limit_across_25_files(self):
        # Case 1: 25 small files -> constrained by default max_files=15
        small_diff = "".join(
            _make_edit_diff(f"pkg_{i // 5}/mod_{i:02d}.py", added=5, deleted=3)
            for i in range(25)
        )
        manifest_small = build_slices(
            diff_text=small_diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        self.assertEqual(len(manifest_small.slices), 2)
        self.assertEqual(manifest_small.total_diff_lines, 25 * 8)
        self.assertEqual(
            sum(s.diff_lines for s in manifest_small.slices),
            manifest_small.total_diff_lines,
        )
        all_files_small = set()
        for s in manifest_small.slices:
            self.assertGreaterEqual(len(s.files), 1)
            self.assertLessEqual(len(s.files), 15)
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLessEqual(s.diff_lines, 549)
            all_files_small.update(s.files)
        self.assertEqual(len(all_files_small), 25)

        # Case 2: 25 medium files (120 lines each) -> constrained by max_lines=499
        medium_diff = "".join(
            _make_edit_diff(f"svc/file_{i:02d}.py", added=80, deleted=40)
            for i in range(25)
        )
        manifest_medium = build_slices(
            diff_text=medium_diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        manifest_medium_repeat = build_slices(
            diff_text=medium_diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        self.assertEqual(manifest_medium.to_dict(), manifest_medium_repeat.to_dict())
        self.assertEqual(manifest_medium.total_diff_lines, 25 * 120)
        self.assertEqual(
            sum(s.diff_lines for s in manifest_medium.slices),
            manifest_medium.total_diff_lines,
        )
        all_files_medium = set()
        for s in manifest_medium.slices:
            self.assertGreaterEqual(len(s.files), 1)
            self.assertLessEqual(len(s.files), 15)
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLessEqual(s.diff_lines, 549)
            all_files_medium.update(s.files)
        self.assertEqual(len(all_files_medium), 25)

    def test_graph_coupled_files_packed_together_over_directory_neighbors(self):
        parts = [
            _make_edit_diff("auth/login.py", added=220),
            _make_edit_diff("payments/billing.py", added=220),
        ]
        for i in range(6):
            parts.append(_make_edit_diff(f"auth/neighbor_{i}.py", added=120))
        diff = "".join(parts)

        edges = [
            {
                "source_file": "auth/login.py",
                "target_file": "payments/billing.py",
                "weight": 10,
                "relation": "CALLS",
            }
        ]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
        )

        coupled_slice = next(
            s for s in manifest.slices if "auth/login.py" in s.files
        )
        self.assertIn("payments/billing.py", coupled_slice.files)
        for i in range(6):
            self.assertNotIn(f"auth/neighbor_{i}.py", coupled_slice.files)
        self.assertLessEqual(coupled_slice.diff_lines, 499)

    def test_large_coupled_component_respects_bounds_and_keeps_strongest_neighbors(self):
        diff = "".join(
            _make_edit_diff(f"pkg_{i}/node_{i:02d}.py", added=30)
            for i in range(12)
        )
        edges = [
            {
                "source_file": f"pkg_{i}/node_{i:02d}.py",
                "target_file": f"pkg_{i + 1}/node_{i + 1:02d}.py",
                "weight": 12 - i,
                "relation": "CALLS",
            }
            for i in range(11)
        ]
        # Boost coupling between node_00 and node_01 strongly
        edges.append(
            {
                "source_file": "pkg_0/node_00.py",
                "target_file": "pkg_1/node_01.py",
                "weight": 50,
                "relation": "IMPORTS",
            }
        )
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
            max_files=10,
        )
        self.assertEqual(len(manifest.slices), 2)
        for s in manifest.slices:
            self.assertLessEqual(len(s.files), 10)
            self.assertLess(s.diff_lines, 500)
        first_slice = manifest.slices[0]
        self.assertIn("pkg_0/node_00.py", first_slice.files)
        self.assertIn("pkg_1/node_01.py", first_slice.files)

    def test_ignore_patterns_exclude_lockfiles_and_generated_files(self):
        diff = "".join(
            [
                _make_edit_diff("package-lock.json", added=100),
                _make_edit_diff("web/package-lock.json", added=50),
                _make_edit_diff("src/api/schema.generated.ts", added=80),
                _make_edit_diff("root.test.js", added=20),
                _make_edit_diff("src/ui/button.test.js", added=20),
                _make_edit_diff("vendor/lib/dep.go", added=40),
                _make_edit_diff("vendor_helpers/keep.go", added=15),
                _make_edit_diff("src/vendor/keep.go", added=15),
                _make_edit_diff("src/proto/msg.pb.go", added=30),
                _make_edit_diff("src/core/service.py", added=25),
            ]
        )
        patterns = [*DEFAULT_IGNORE_PATTERNS, "**/*.test.js", "src/**/*.pb.go"]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=patterns,
        )
        expected_ignored = {
            "package-lock.json",
            "web/package-lock.json",
            "src/api/schema.generated.ts",
            "root.test.js",
            "src/ui/button.test.js",
            "vendor/lib/dep.go",
            "src/proto/msg.pb.go",
        }
        expected_kept = {
            "vendor_helpers/keep.go",
            "src/vendor/keep.go",
            "src/core/service.py",
        }
        self.assertEqual(set(manifest.ignored_files), expected_ignored)
        actual_kept = {f for s in manifest.slices for f in s.files}
        self.assertEqual(actual_kept, expected_kept)
        self.assertEqual(manifest.total_diff_lines, 55)

    def test_single_oversized_file_splits_under_500_by_hunks_and_indivisible_chunks(self):
        # 1. Multi-hunk file where each hunk fits under 499, total = 650
        multi_diff = _make_multi_hunk_diff("src/multi.py", [200, 200, 250])
        multi_manifest = build_slices(
            diff_text=multi_diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        self.assertEqual(len(multi_manifest.slices), 2)
        self.assertEqual(multi_manifest.total_diff_lines, 650)
        for s in multi_manifest.slices:
            self.assertEqual(s.files, ["src/multi.py"])
            self.assertLess(s.diff_lines, 500)
            self.assertFalse(s.oversized_hunk)
        self.assertEqual(
            [s.diff_lines for s in multi_manifest.slices],
            [400, 250],
        )

        # 2. Single 700-line new file WITHOUT outline
        big_new_diff = _make_new_file_diff("src/big_new.py", 700)
        no_outline_manifest = build_slices(
            diff_text=big_new_diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        self.assertEqual(no_outline_manifest.total_diff_lines, 700)
        self.assertGreaterEqual(len(no_outline_manifest.slices), 2)
        self.assertEqual(
            sum(s.diff_lines for s in no_outline_manifest.slices), 700
        )
        for s in no_outline_manifest.slices:
            self.assertEqual(s.files, ["src/big_new.py"])
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLess(s.diff_lines, 500)
            self.assertTrue(s.oversized_hunk)
            for h in s.hunks:
                self.assertTrue(h["oversized_hunk"])
                self.assertIn("split_note", h)
        self.assertTrue(no_outline_manifest.warnings)

        # 3. Single 700-line new file WITH file_outlines (clean split at decl line 351)
        outlines = {
            "src/big_new.py": [
                {"name": "part_a", "start_line": 1},
                {"name": "part_b", "start_line": 351},
            ]
        }
        outline_manifest = build_slices(
            diff_text=big_new_diff,
            graph_edges=[],
            file_outlines=outlines,
            ignore_patterns=[],
        )
        self.assertEqual(len(outline_manifest.slices), 2)
        self.assertEqual(
            [s.diff_lines for s in outline_manifest.slices],
            [350, 350],
        )
        self.assertEqual(outline_manifest.slices[0].hunks[0]["new_start"], 1)
        self.assertEqual(outline_manifest.slices[0].hunks[0]["new_count"], 350)
        self.assertEqual(outline_manifest.slices[1].hunks[0]["new_start"], 351)
        self.assertEqual(outline_manifest.slices[1].hunks[0]["new_count"], 350)
        for s in outline_manifest.slices:
            self.assertTrue(s.oversized_hunk)
            self.assertLess(s.diff_lines, 500)

        # 4. Single declaration exceeding max_lines still splits under max_lines
        huge_decl_outlines = {
            "src/big_new.py": [
                {"name": "header", "start_line": 1},
                {"name": "giant_fn", "start_line": 51},
            ]
        }
        huge_decl_manifest = build_slices(
            diff_text=big_new_diff,
            graph_edges=[],
            file_outlines=huge_decl_outlines,
            ignore_patterns=[],
        )
        self.assertEqual(huge_decl_manifest.total_diff_lines, 700)
        for s in huge_decl_manifest.slices:
            self.assertLess(s.diff_lines, 500)
            self.assertTrue(s.oversized_hunk)

    def test_oversized_hunk_with_mixed_context_add_delete_preserves_counts(self):
        lines = [
            "diff --git a/src/mixed.py b/src/mixed.py",
            "--- a/src/mixed.py",
            "+++ b/src/mixed.py",
            "@@ -1,310 +1,310 @@ class Mixed:",
        ]
        for i in range(300):
            lines.append(f"-old_{i}")
            lines.append(f"+new_{i}")
        for i in range(10):
            lines.append(f" ctx_{i}")
        diff = "\n".join(lines) + "\n"

        manifest = build_slices(
            diff_text=diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
        )
        self.assertEqual(manifest.total_diff_lines, 600)
        self.assertEqual(sum(s.diff_lines for s in manifest.slices), 600)
        self.assertEqual(len(manifest.slices), 2)
        for s in manifest.slices:
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLessEqual(s.diff_lines, 499)
            self.assertTrue(s.oversized_hunk)
        total_old = sum(h["old_count"] for s in manifest.slices for h in s.hunks)
        total_new = sum(h["new_count"] for s in manifest.slices for h in s.hunks)
        self.assertEqual(total_old, 310)
        self.assertEqual(total_new, 310)

    def test_exact_boundary_499_not_split_500_split_when_slack_zero(self):
        diff_499 = _make_new_file_diff("src/exact.py", 499)
        m499 = build_slices(diff_499, [], None, [], tail_slack_lines=0)
        self.assertEqual(len(m499.slices), 1)
        self.assertEqual(m499.slices[0].diff_lines, 499)
        self.assertFalse(m499.slices[0].oversized_hunk)

        diff_500 = _make_new_file_diff("src/exact.py", 500)
        m500 = build_slices(diff_500, [], None, [], tail_slack_lines=0)
        self.assertEqual(len(m500.slices), 2)
        for s in m500.slices:
            self.assertLess(s.diff_lines, 500)
            self.assertTrue(s.oversized_hunk)
        self.assertEqual(sum(s.diff_lines for s in m500.slices), 500)

    def test_tail_slack_avoids_tiny_fragments_for_single_file_and_oversized_hunk(self):
        # Default max_lines=499, tail_slack_lines=50 -> hard_max_lines=549.
        m549 = build_slices(_make_new_file_diff("src/slack.py", 549), [], None, [])
        self.assertEqual(len(m549.slices), 1)
        self.assertEqual(m549.slices[0].diff_lines, 549)
        self.assertFalse(m549.slices[0].oversized_hunk)

        m550 = build_slices(_make_new_file_diff("src/slack.py", 550), [], None, [])
        self.assertEqual(len(m550.slices), 2)
        self.assertEqual(sum(s.diff_lines for s in m550.slices), 550)
        self.assertTrue(all(s.oversized_hunk and s.diff_lines <= 549 for s in m550.slices))

        # 1020-line oversized hunk folds the 22-line tail back -> [499, 521] with consistent chunk metadata.
        m1020 = build_slices(_make_new_file_diff("src/huge.py", 1020), [], None, [])
        self.assertEqual([s.diff_lines for s in m1020.slices], [499, 521])
        self.assertEqual([s.hunks[0]["chunk_index"] for s in m1020.slices], [1, 2])
        self.assertEqual([s.hunks[0]["chunk_count"] for s in m1020.slices], [2, 2])
        self.assertIn("1/2", m1020.slices[0].hunks[0]["split_note"])
        self.assertIn("2/2", m1020.slices[1].hunks[0]["split_note"])

        # Multi-hunk file (300 + 180 + 40 = 520 <= 549) stays in one slice.
        multi_520 = _make_multi_hunk_diff("src/multi_520.py", [300, 180, 40])
        m_multi_520 = build_slices(multi_520, [], None, [])
        self.assertEqual(len(m_multi_520.slices), 1)
        self.assertEqual(m_multi_520.slices[0].diff_lines, 520)

        # Multi-hunk file (300 + 250 + 250 + 30 = 830): trailing 30-line unit folds back into previous unit.
        multi_830 = _make_multi_hunk_diff("src/multi_830.py", [300, 250, 250, 30])
        m_multi_830 = build_slices(multi_830, [], None, [])
        self.assertEqual([s.diff_lines for s in m_multi_830.slices], [300, 530])

    def test_default_max_files_15_keeps_14_small_files_in_one_slice(self):
        diff_14 = "".join(_make_edit_diff(f"src/mod_{i:02d}.py", added=10) for i in range(14))
        m14 = build_slices(diff_14, [], None, [])
        self.assertEqual(len(m14.slices), 1)
        self.assertEqual(len(m14.slices[0].files), 14)

        diff_16 = "".join(_make_edit_diff(f"src/mod_{i:02d}.py", added=10) for i in range(16))
        m16 = build_slices(diff_16, [], None, [])
        self.assertEqual(len(m16.slices), 2)
        self.assertTrue(all(len(s.files) <= 15 for s in m16.slices))

    def test_invalid_tail_slack_lines_raises_value_error(self):
        diff = _make_edit_diff("src/a.py", added=5)
        for bad in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                build_slices(diff, [], None, [], tail_slack_lines=bad)  # type: ignore[arg-type]

    def test_binary_and_empty_diff_handled(self):
        for empty in ("", "   \n\t\n"):
            m = build_slices(empty, [], None, list(DEFAULT_IGNORE_PATTERNS))
            self.assertEqual(m.slices, [])
            self.assertEqual(m.ignored_files, [])
            self.assertEqual(m.binary_files, [])
            self.assertEqual(m.total_diff_lines, 0)

        binary_diff = "\n".join(
            [
                "diff --git a/vendor/img.png b/vendor/img.png",
                "new file mode 100644",
                "Binary files /dev/null and b/vendor/img.png differ",
                "diff --git a/data.bin b/data.bin",
                "GIT binary patch",
                "literal 2",
                "KcmZQ",
                "",
            ]
        )
        m_bin = build_slices(binary_diff, [], None, ["vendor/**"])
        self.assertEqual(m_bin.slices, [])
        self.assertEqual(set(m_bin.binary_files), {"vendor/img.png", "data.bin"})
        self.assertEqual(m_bin.ignored_files, [])
        self.assertEqual(m_bin.total_diff_lines, 0)

        rename_only = "\n".join(
            [
                "diff --git a/src/a.py b/src/b.py",
                "similarity index 100%",
                "rename from src/a.py",
                "rename to src/b.py",
            ]
        ) + "\n"
        m_ren = build_slices(rename_only, [], None, [])
        self.assertEqual(m_ren.slices, [])
        self.assertEqual(m_ren.total_diff_lines, 0)

        ignored_only = _make_edit_diff("package-lock.json", added=500)
        m_ign = build_slices(ignored_only, [], None, ["package-lock.json"])
        self.assertEqual(m_ign.slices, [])
        self.assertEqual(m_ign.ignored_files, ["package-lock.json"])
        self.assertEqual(m_ign.total_diff_lines, 0)

    def test_graph_context_includes_touching_edges_and_risk_labels(self):
        diff = "".join(
            [
                _make_edit_diff("src/auth.py", added=10),
                _make_edit_diff("src/tokens.py", added=10),
            ]
        )
        edges = [
            {
                "source_file": "src/auth.py",
                "target_file": "src/tokens.py",
                "weight": 5,
                "relation": "CALLS",
                "risk": "HIGH",
            },
            {
                "source_file": "src/api/routes.py",
                "target_file": "src/auth.py",
                "weight": 3,
                "relation": "IMPORTS",
                "risk_labels": ["security", "entrypoint"],
            },
            {
                "source_file": "unrelated/a.py",
                "target_file": "unrelated/b.py",
                "weight": 9,
                "relation": "CALLS",
            },
        ]
        manifest = build_slices(diff, edges, None, [])
        self.assertEqual(len(manifest.slices), 1)
        ctx = manifest.slices[0].graph_context
        self.assertEqual(len(ctx["edges"]), 2)
        self.assertIn("src/api/routes.py", ctx["external_neighbors"])
        self.assertEqual(ctx["risk_labels"], ["HIGH", "entrypoint", "security"])

        roundtrip = SliceManifest.from_dict(manifest.to_dict())
        self.assertEqual(roundtrip, manifest)

    def test_uncoupled_files_pack_by_parent_directory_proximity(self):
        diff = "".join(
            [
                _make_edit_diff("alpha/a.py", added=150),
                _make_edit_diff("beta/b.py", added=150),
                _make_edit_diff("alpha/c.py", added=150),
                _make_edit_diff("beta/d.py", added=150),
            ]
        )
        manifest = build_slices(diff, [], None, [])
        self.assertEqual(len(manifest.slices), 2)
        file_sets = [set(s.files) for s in manifest.slices]
        self.assertIn({"alpha/a.py", "alpha/c.py"}, file_sets)
        self.assertIn({"beta/b.py", "beta/d.py"}, file_sets)

    def test_invalid_bounds_raise_value_error(self):
        diff = _make_edit_diff("a.py", added=1)
        with self.assertRaises(ValueError):
            build_slices(diff, [], None, [], max_files=0)
        with self.assertRaises(ValueError):
            build_slices(diff, [], None, [], max_lines=0)
        with self.assertRaises(ValueError):
            build_slices(diff, [], None, [], max_files=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            build_slices(diff, [], None, [], max_lines=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            build_slices(diff, [], None, [], max_lines=1.5)  # type: ignore[arg-type]

    def test_ignore_glob_bracket_expressions_safe_and_no_slash_crossing(self):
        diff = "".join(
            [
                _make_edit_diff("src/x/y.py", added=5),
                _make_edit_diff("src/xby.py", added=5),
                _make_edit_diff("src/xay.py", added=5),
                _make_edit_diff("src/].py", added=5),
                _make_edit_diff("src/^.py", added=5),
                _make_edit_diff("src/[.py", added=5),
                _make_edit_diff("src/keep.py", added=5),
            ]
        )
        patterns = [
            "src/x[!a]y.py",  # must match src/xby.py, NOT src/x/y.py or src/xay.py
            "src/[^].py",     # literal ^ inside bracket expression (POSIX fnmatch)
            "src/[]a].py",    # literal ] first inside bracket expression
            "src/[[]*.py",    # must not emit FutureWarning under -W error
            "src/[a--b].py",  # must not emit FutureWarning under -W error
            "src/[a&&b].py",  # must not emit FutureWarning under -W error
            "src/[z-a].py",   # reversed range must not raise re.error
        ]
        manifest = build_slices(diff, [], None, patterns)
        self.assertEqual(
            set(manifest.ignored_files),
            {"src/xby.py", "src/].py", "src/^.py", "src/[.py"},
        )
        kept = {f for s in manifest.slices for f in s.files}
        self.assertEqual(kept, {"src/x/y.py", "src/xay.py", "src/keep.py"})

    def test_double_star_slash_requires_path_segment_boundary(self):
        diff = "".join(
            [
                _make_edit_diff("ab.py", added=5),
                _make_edit_diff("a/file.py", added=5),
                _make_edit_diff("alpha/nested/file.py", added=5),
                _make_edit_diff("b.py", added=5),
                _make_edit_diff("sub/b.py", added=5),
                _make_edit_diff("src/c.py", added=5),
                _make_edit_diff("src/deep/c.py", added=5),
                _make_edit_diff("keep.py", added=5),
            ]
        )
        manifest = build_slices(
            diff,
            [],
            None,
            ["a**/", "**/b.py", "src/**/c.py"],
        )
        self.assertEqual(
            set(manifest.ignored_files),
            {
                "a/file.py",
                "alpha/nested/file.py",
                "b.py",
                "sub/b.py",
                "src/c.py",
                "src/deep/c.py",
            },
        )
        kept = {f for s in manifest.slices for f in s.files}
        self.assertEqual(kept, {"ab.py", "keep.py"})

    def test_path_normalization_collapses_redundant_slashes_and_deduplicates_typechange(self):
        diff = "".join(
            [
                _make_edit_diff("auth/login.py", added=220),
                _make_edit_diff("payments/billing.py", added=220),
                _make_edit_diff("auth/other.py", added=120),
                # Typechange: same ignored path appears twice in git diff
                _make_edit_diff("vendor/link.go", deleted=1, added=0),
                _make_edit_diff("vendor/link.go", added=2),
            ]
        )
        edges = [
            {
                "source_file": "./auth//./login.py",
                "target_file": "payments/./billing.py",
                "weight": 10,
                "relation": "CALLS",
            }
        ]
        manifest = build_slices(diff, edges, None, ["vendor/**"])
        coupled_slice = next(s for s in manifest.slices if "auth/login.py" in s.files)
        self.assertIn("payments/billing.py", coupled_slice.files)
        self.assertEqual(manifest.ignored_files, ["vendor/link.go"])

    def test_two_hop_shared_external_neighbor_groups_files_without_polluting_graph_context(self):
        diff = "".join(
            [
                _make_edit_diff("a/x.py", added=10),
                _make_edit_diff("a/d1.py", added=10),
                _make_edit_diff("z/y.py", added=10),
                _make_edit_diff("z/d2.py", added=10),
            ]
        )
        edges = [
            {
                "source_file": "a/x.py",
                "target_file": "shared/contract.py",
                "weight": 2.0,
                "relation": "CALLS",
            },
            {
                "source_file": "z/y.py",
                "target_file": "shared/contract.py",
                "weight": 2.0,
                "relation": "CALLS",
            },
        ]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
            max_files=2,
        )
        coupled_slice = next(s for s in manifest.slices if "a/x.py" in s.files)
        self.assertEqual(coupled_slice.files, ["a/x.py", "z/y.py"])
        ctx_edges = coupled_slice.graph_context["edges"]
        self.assertEqual(len(ctx_edges), 2)
        for edge in ctx_edges:
            endpoints = {edge["source_file"], edge["target_file"]}
            self.assertNotEqual(endpoints, {"a/x.py", "z/y.py"})
            self.assertIn("shared/contract.py", endpoints)
        self.assertEqual(
            coupled_slice.graph_context["external_neighbors"],
            ["shared/contract.py"],
        )

    def test_two_hop_hub_damping_prevents_glueing_unrelated_files(self):
        parts = [
            _make_edit_diff("pkg_a/f1.py", added=220),
            _make_edit_diff("pkg_a/f2.py", added=220),
            _make_edit_diff("pkg_b/m.py", added=220),
            _make_edit_diff("pkg_b/sibling.py", added=220),
            _make_edit_diff("pkg_c/m.py", added=220),
            _make_edit_diff("pkg_c/sibling.py", added=220),
        ]
        hub_callers = ["pkg_a/f1.py", "pkg_b/m.py", "pkg_c/m.py"]
        for i in range(7):
            path = f"pkg_d{i}/m.py"
            parts.append(_make_edit_diff(path, added=100))
            hub_callers.append(path)
        self.assertEqual(len(hub_callers), 10)
        self.assertEqual(len({p.split("/")[0] for p in hub_callers}), 10)

        diff = "".join(parts)
        edges = [
            {
                "source_file": "pkg_a/f1.py",
                "target_file": "pkg_a/f2.py",
                "weight": 5.0,
                "relation": "CALLS",
            },
            *[
                {
                    "source_file": caller,
                    "target_file": "common/logger.py",
                    "weight": 1.0,
                    "relation": "CALLS",
                }
                for caller in hub_callers
            ],
        ]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
            max_files=10,
            max_lines=499,
        )
        slice_a = next(s for s in manifest.slices if "pkg_a/f1.py" in s.files)
        slice_b = next(s for s in manifest.slices if "pkg_b/m.py" in s.files)
        slice_c = next(s for s in manifest.slices if "pkg_c/m.py" in s.files)

        self.assertEqual(slice_a.files, ["pkg_a/f1.py", "pkg_a/f2.py"])
        self.assertEqual(slice_b.files, ["pkg_b/m.py", "pkg_b/sibling.py"])
        self.assertEqual(slice_c.files, ["pkg_c/m.py", "pkg_c/sibling.py"])
        self.assertNotEqual(slice_b.slice_id, slice_c.slice_id)
        for s in manifest.slices:
            for edge in s.graph_context["edges"]:
                endpoints = {edge["source_file"], edge["target_file"]}
                self.assertFalse(
                    len(endpoints & set(hub_callers)) == 2,
                    f"unexpected synthetic edge between hub callers: {edge}",
                )

    def test_large_connected_component_splits_along_weak_bridge_community(self):
        clique_a = [f"alpha/a{i}.py" for i in range(6)]
        clique_b = [f"beta/b{i}.py" for i in range(6)]
        diff = "".join(_make_edit_diff(p, added=10) for p in clique_a + clique_b)
        edges: list[dict[str, object]] = []
        for clique in (clique_a, clique_b):
            for i in range(len(clique)):
                for j in range(i + 1, len(clique)):
                    edges.append(
                        {
                            "source_file": clique[i],
                            "target_file": clique[j],
                            "weight": 5.0,
                            "relation": "CALLS",
                        }
                    )
        edges.append(
            {
                "source_file": clique_a[-1],
                "target_file": clique_b[0],
                "weight": 0.5,
                "relation": "CALLS",
            }
        )
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
            max_files=10,
        )
        self.assertEqual(len(manifest.slices), 2)
        slice_file_sets = [set(s.files) for s in manifest.slices]
        self.assertIn(set(clique_a), slice_file_sets)
        self.assertIn(set(clique_b), slice_file_sets)

    def test_line_oversized_component_splits_along_weak_bridge_community(self):
        clique_a = [f"alpha/a{i}.py" for i in range(3)]
        clique_b = [f"beta/b{i}.py" for i in range(3)]
        diff = "".join(_make_edit_diff(p, added=100) for p in clique_a + clique_b)
        edges: list[dict[str, object]] = []
        for clique in (clique_a, clique_b):
            for i in range(len(clique)):
                for j in range(i + 1, len(clique)):
                    edges.append(
                        {
                            "source_file": clique[i],
                            "target_file": clique[j],
                            "weight": 5.0,
                            "relation": "CALLS",
                        }
                    )
        edges.append(
            {
                "source_file": clique_a[-1],
                "target_file": clique_b[0],
                "weight": 0.5,
                "relation": "CALLS",
            }
        )
        manifest = build_slices(
            diff_text=diff,
            graph_edges=edges,
            file_outlines=None,
            ignore_patterns=[],
            max_files=10,
            max_lines=499,
        )
        self.assertEqual(len(manifest.slices), 2)
        slice_file_sets = [set(s.files) for s in manifest.slices]
        self.assertIn(set(clique_a), slice_file_sets)
        self.assertIn(set(clique_b), slice_file_sets)

    def test_co_change_edges_param_fuses_implicit_coupling_and_exposes_relation(self):
        diff = "".join(
            [
                _make_edit_diff("db/m1.sql", added=220),
                _make_edit_diff("db/other.sql", added=220),
                _make_edit_diff("app/model.py", added=220),
                _make_edit_diff("app/other.py", added=220),
            ]
        )
        co_change = [
            {
                "source_file": "db/m1.sql",
                "target_file": "app/model.py",
                "weight": 0.9,
                "relation": "CO_CHANGE",
            }
        ]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
            co_change_edges=co_change,
        )
        coupled_slice = next(s for s in manifest.slices if "db/m1.sql" in s.files)
        self.assertEqual(coupled_slice.files, ["app/model.py", "db/m1.sql"])
        self.assertEqual(
            coupled_slice.graph_context["edges"],
            [
                {
                    "source_file": "db/m1.sql",
                    "target_file": "app/model.py",
                    "weight": 0.9,
                    "relation": "CO_CHANGE",
                }
            ],
        )

    def test_ignored_and_binary_paths_excluded_from_two_hop_clustering_and_graph_context(self):
        diff = "".join(
            [
                _make_edit_diff("pkg_a/alpha.py", added=5),
                _make_edit_diff("pkg_a/other.py", added=5),
                _make_edit_diff("pkg_b/beta.py", added=5),
                _make_edit_diff("pkg_b/other.py", added=5),
                _make_edit_diff("package-lock.json", added=5),
                (
                    "diff --git a/assets/logo.bin b/assets/logo.bin\n"
                    "Binary files a/assets/logo.bin and b/assets/logo.bin differ\n"
                ),
            ]
        )
        co_change = [
            {
                "source_file": "pkg_a/alpha.py",
                "target_file": "package-lock.json",
                "weight": 0.9,
                "relation": "CO_CHANGE",
            },
            {
                "source_file": "pkg_b/beta.py",
                "target_file": "package-lock.json",
                "weight": 0.9,
                "relation": "CO_CHANGE",
            },
            {
                "source_file": "pkg_a/alpha.py",
                "target_file": "vendor/shared.go",
                "weight": 0.8,
                "relation": "CO_CHANGE",
            },
            {
                "source_file": "pkg_b/beta.py",
                "target_file": "vendor/shared.go",
                "weight": 0.8,
                "relation": "CO_CHANGE",
            },
            {
                "source_file": "pkg_a/alpha.py",
                "target_file": "assets/logo.bin",
                "weight": 0.7,
                "relation": "CO_CHANGE",
            },
            {
                "source_file": "pkg_b/beta.py",
                "target_file": "assets/logo.bin",
                "weight": 0.7,
                "relation": "CO_CHANGE",
            },
        ]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=["package-lock.json", "vendor/**"],
            max_files=2,
            co_change_edges=co_change,
        )
        slice_file_sets = [set(s.files) for s in manifest.slices]
        self.assertEqual(
            slice_file_sets,
            [{"pkg_a/alpha.py", "pkg_a/other.py"}, {"pkg_b/beta.py", "pkg_b/other.py"}],
        )
        for slc in manifest.slices:
            self.assertEqual(slc.graph_context["edges"], [])
            self.assertEqual(slc.graph_context["external_neighbors"], [])

    def test_renamed_file_inherits_historical_co_change_edges_in_clustering_and_graph_context(
        self,
    ):
        rename_diff = "\n".join(
            [
                "diff --git a/pkg_a/old_mod.py b/pkg_a/new_mod.py",
                "similarity index 90%",
                "rename from pkg_a/old_mod.py",
                "rename to pkg_a/new_mod.py",
                "--- a/pkg_a/old_mod.py",
                "+++ b/pkg_a/new_mod.py",
                "@@ -1,2 +1,2 @@",
                " keep",
                "-old_val = 1",
                "+new_val = 2",
                "",
            ]
        )
        diff = "".join(
            [
                rename_diff,
                _make_edit_diff("pkg_a/sibling.py", added=5),
                _make_edit_diff("pkg_b/partner.py", added=5),
                _make_edit_diff("pkg_b/sibling.py", added=5),
            ]
        )
        co_change = [
            {
                "source_file": "pkg_a/old_mod.py",
                "target_file": "pkg_b/partner.py",
                "weight": 0.9,
                "relation": "CO_CHANGE",
            }
        ]
        co_change_snapshot = [dict(edge) for edge in co_change]
        manifest = build_slices(
            diff_text=diff,
            graph_edges=[],
            file_outlines=None,
            ignore_patterns=[],
            max_files=2,
            co_change_edges=co_change,
        )
        self.assertEqual(co_change, co_change_snapshot)
        coupled_slice = next(s for s in manifest.slices if "pkg_a/new_mod.py" in s.files)
        self.assertEqual(coupled_slice.files, ["pkg_a/new_mod.py", "pkg_b/partner.py"])
        self.assertEqual(
            coupled_slice.graph_context["edges"],
            [
                {
                    "source_file": "pkg_a/new_mod.py",
                    "target_file": "pkg_b/partner.py",
                    "weight": 0.9,
                    "relation": "CO_CHANGE",
                }
            ],
        )
        self.assertNotIn("pkg_a/old_mod.py", coupled_slice.graph_context["external_neighbors"])


class TestSlicerRealGitE2E(unittest.TestCase):
    def _git(self, cwd: str, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return proc.stdout

    def _init_repo(self, cwd: str) -> None:
        self._git(cwd, "init", "-b", "main")
        self._git(cwd, "config", "user.email", "e2e@example.com")
        self._git(cwd, "config", "user.name", "E2E Tester")
        self._git(cwd, "config", "core.quotepath", "true")

    def test_real_git_diff_edge_cases_and_root_anchored_ignores(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            self._init_repo(tmp)

            # Base commit with diverse real files
            (p / "dir with spaces").mkdir()
            (p / "dir with spaces/old name.py").write_text("a = 1\nb = 2\n", encoding="utf-8")
            (p / "dir b").mkdir()
            copy_body = "\n".join(f"item_{i} = {i}" for i in range(25)) + "\n"
            (p / "dir b/src.py").write_text(copy_body, encoding="utf-8")
            (p / "exec_only.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            (p / "sym_link").symlink_to("exec_only.sh")
            (p / "no_nl.py").write_bytes(b"old = 1")
            (p / "crlf_ctrl.py").write_bytes(b"a = 1\r\nb = 2\r\n")
            (p / "logo.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe")
            (p / 'quote"file.py').write_text("q = 1\n", encoding="utf-8")
            (p / "back\\slash.py").write_text("bs = 1\n", encoding="utf-8")
            (p / "with\ttab.py").write_text("tb = 1\n", encoding="utf-8")
            (p / "root.py").write_text("r = 1\n", encoding="utf-8")
            (p / "sub").mkdir()
            (p / "sub/root.py").write_text("r = 1\n", encoding="utf-8")
            (p / "vendor").mkdir()
            (p / "vendor/dep.py").write_text("v = 1\n", encoding="utf-8")
            (p / "vendor_extra").mkdir()
            (p / "vendor_extra/gen.py").write_text("g = 1\n", encoding="utf-8")
            (p / "nested/vendor_extra").mkdir(parents=True)
            (p / "nested/vendor_extra/keep.py").write_text("k = 1\n", encoding="utf-8")

            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "base")
            base_sha = self._git(tmp, "rev-parse", "HEAD").strip()

            # PR commit
            (p / "dir with spaces/old name.py").unlink()
            (p / "dir with spaces/café_new.py").write_text("a = 1\nb = 3\n", encoding="utf-8")
            (p / "dir b/dst.py").write_text(copy_body, encoding="utf-8")
            os.chmod(p / "exec_only.sh", 0o755)
            (p / "sym_link").unlink()
            (p / "sym_link").symlink_to("root.py")
            (p / "no_nl.py").write_bytes(b"new = 2")
            (p / "crlf_ctrl.py").write_bytes(
                'a = "x\fy\vz"\r\nb = "\u2028ok"\r\nc = 3\r\n'.encode("utf-8")
            )
            (p / "logo.bin").write_bytes(b"\x00\x01\x02\x04\xff\xaa\xbb")
            (p / 'quote"file.py').write_text("q = 2\n", encoding="utf-8")
            (p / "back\\slash.py").write_text("bs = 2\n", encoding="utf-8")
            (p / "with\ttab.py").write_text("tb = 2\n", encoding="utf-8")
            (p / "root.py").write_text("r = 2\n", encoding="utf-8")
            (p / "sub/root.py").write_text("r = 2\n", encoding="utf-8")
            (p / "vendor/dep.py").write_text("v = 2\n", encoding="utf-8")
            (p / "vendor_extra/gen.py").write_text("g = 2\n", encoding="utf-8")
            (p / "nested/vendor_extra/keep.py").write_text("k = 2\n", encoding="utf-8")

            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "pr")

            diff_copy = self._git(
                tmp, "diff", "-M", "-C", "--find-copies-harder", base_sha, "HEAD"
            )
            parsed = parse_unified_diff(diff_copy)
            by_path = {fd.path: fd for fd in parsed}

            # Copy with " b/" in directory name must resolve via copy to header
            self.assertIn("dir b/dst.py", by_path)
            self.assertFalse(by_path["dir b/dst.py"].is_rename)
            self.assertEqual(by_path["dir b/dst.py"].diff_lines, 0)

            # Rename from unquoted space path to C-escaped Unicode path
            self.assertIn("dir with spaces/café_new.py", by_path)
            self.assertTrue(by_path["dir with spaces/café_new.py"].is_rename)
            self.assertEqual(
                by_path["dir with spaces/café_new.py"].old_path,
                "dir with spaces/old name.py",
            )

            # C-escaped quote, backslash, tab paths
            self.assertEqual(by_path['quote"file.py'].diff_lines, 2)
            self.assertEqual(by_path["back\\slash.py"].diff_lines, 2)
            self.assertEqual(by_path["with\ttab.py"].diff_lines, 2)

            # Mode-only change, symlink edit, no-newline, CRLF+control chars, binary
            self.assertEqual(by_path["exec_only.sh"].diff_lines, 0)
            self.assertEqual(by_path["sym_link"].diff_lines, 2)
            self.assertEqual(by_path["no_nl.py"].diff_lines, 2)
            self.assertEqual(by_path["crlf_ctrl.py"].diff_lines, 5)
            self.assertTrue(by_path["logo.bin"].is_binary)

            # Binary patch (--binary) also parses cleanly
            diff_bin = self._git(tmp, "diff", "--binary", base_sha, "HEAD", "--", "logo.bin")
            parsed_bin = parse_unified_diff(diff_bin)
            self.assertEqual(len(parsed_bin), 1)
            self.assertTrue(parsed_bin[0].is_binary)
            self.assertEqual(parsed_bin[0].path, "logo.bin")

            # Root-anchored /root.py must ignore ONLY root.py, NOT sub/root.py;
            # vendor/** and vendor_extra/ must ignore root vendor dirs, NOT nested/vendor_extra/
            manifest = build_slices(
                diff_copy,
                graph_edges=[],
                file_outlines=None,
                ignore_patterns=["vendor/**", "vendor_extra/", "/root.py"],
            )
            self.assertEqual(
                set(manifest.ignored_files),
                {"vendor/dep.py", "vendor_extra/gen.py", "root.py"},
            )
            self.assertEqual(manifest.binary_files, ["logo.bin"])
            sliced_files = {f for s in manifest.slices for f in s.files}
            self.assertIn("sub/root.py", sliced_files)
            self.assertIn("nested/vendor_extra/keep.py", sliced_files)
            self.assertNotIn("root.py", sliced_files)

            # All-ignored real git diff produces 0 slices
            diff_only_ignored = self._git(
                tmp, "diff", base_sha, "HEAD", "--", "vendor/dep.py", "root.py"
            )
            m_all_ign = build_slices(
                diff_only_ignored,
                graph_edges=[],
                file_outlines=None,
                ignore_patterns=["vendor/**", "/root.py"],
            )
            self.assertEqual(m_all_ign.slices, [])
            self.assertEqual(m_all_ign.total_diff_lines, 0)
            self.assertEqual(set(m_all_ign.ignored_files), {"vendor/dep.py", "root.py"})

    def test_real_git_diff_cyclic_graph_35_files_1200_line_file_and_499_500_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            self._init_repo(tmp)
            (p / "README.md").write_text("init\n", encoding="utf-8")
            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "base")
            base_sha = self._git(tmp, "rev-parse", "HEAD").strip()

            # 35 files across 7 packages with cyclic + weighted graph edges
            edges: list[dict] = []
            for i in range(35):
                d = p / f"pkg_{i % 7}"
                d.mkdir(exist_ok=True)
                body = "\n".join(f"v_{j} = {j}" for j in range(20 + (i % 5) * 35)) + "\n"
                (d / f"mod_{i:02d}.py").write_text(body, encoding="utf-8")
            for i in range(15):
                a = f"pkg_{i % 7}/mod_{i:02d}.py"
                b = f"pkg_{(i + 1) % 15 % 7}/mod_{(i + 1) % 15:02d}.py"
                edges.append(
                    {"source_file": a, "target_file": b, "weight": (i % 5) + 1, "relation": "CALLS"}
                )
            edges.append(
                {
                    "source_file": "pkg_0/mod_00.py",
                    "target_file": "pkg_0/mod_07.py",
                    "weight": 100,
                    "relation": "CALLS",
                }
            )
            edges.append(
                {
                    "source_file": "pkg_0/mod_07.py",
                    "target_file": "pkg_0/mod_00.py",
                    "weight": 100,
                    "relation": "CALLS",
                }
            )

            # 1,200-line single-file addition with 4 outline blocks of 300 lines each
            giant_lines: list[str] = []
            for fn_idx in range(4):
                giant_lines.append(f"def block_{fn_idx}():")
                for k in range(299):
                    giant_lines.append(f"    val_{fn_idx}_{k} = {k}")
            (p / "giant.py").write_text("\n".join(giant_lines) + "\n", encoding="utf-8")

            # Exact 499-line vs 500-line real git diffs
            (p / "exact_499.py").write_text(
                "\n".join(f"a_{i} = {i}" for i in range(499)) + "\n", encoding="utf-8"
            )
            (p / "exact_500.py").write_text(
                "\n".join(f"b_{i} = {i}" for i in range(500)) + "\n", encoding="utf-8"
            )

            self._git(tmp, "add", ".")
            self._git(tmp, "commit", "-m", "pr")

            diff_35 = self._git(
                tmp, "diff", base_sha, "HEAD", "--", *(f"pkg_{k}" for k in range(7))
            )
            m35 = build_slices(diff_35, edges, None, [])
            m35_repeat = build_slices(diff_35, edges, None, [])
            self.assertEqual(m35.to_dict(), m35_repeat.to_dict())
            self.assertEqual(len({f for s in m35.slices for f in s.files}), 35)
            for s in m35.slices:
                self.assertGreaterEqual(len(s.files), 1)
                self.assertLessEqual(len(s.files), 15)
                self.assertGreaterEqual(s.diff_lines, 1)
                self.assertLessEqual(s.diff_lines, 549)
            s_coupled = next(s for s in m35.slices if "pkg_0/mod_00.py" in s.files)
            self.assertIn("pkg_0/mod_07.py", s_coupled.files)

            diff_giant = self._git(tmp, "diff", base_sha, "HEAD", "--", "giant.py")
            mg_no = build_slices(diff_giant, [], None, [])
            self.assertEqual(mg_no.total_diff_lines, 1200)
            self.assertEqual(sum(s.diff_lines for s in mg_no.slices), 1200)
            self.assertGreaterEqual(len(mg_no.slices), 3)
            for s in mg_no.slices:
                self.assertTrue(s.oversized_hunk)
                self.assertLessEqual(s.diff_lines, 549)

            outlines = {
                "giant.py": [
                    {"name": f"block_{i}", "start_line": i * 300 + 1} for i in range(4)
                ]
            }
            mg_out = build_slices(diff_giant, [], outlines, [])
            self.assertEqual([s.diff_lines for s in mg_out.slices], [300, 300, 300, 300])
            self.assertEqual(
                [s.hunks[0]["new_start"] for s in mg_out.slices], [1, 301, 601, 901]
            )
            self.assertTrue(all(s.oversized_hunk for s in mg_out.slices))

            m499 = build_slices(
                self._git(tmp, "diff", base_sha, "HEAD", "--", "exact_499.py"),
                [],
                None,
                [],
                tail_slack_lines=0,
            )
            self.assertEqual(len(m499.slices), 1)
            self.assertEqual(m499.slices[0].diff_lines, 499)
            self.assertFalse(m499.slices[0].oversized_hunk)

            m500 = build_slices(
                self._git(tmp, "diff", base_sha, "HEAD", "--", "exact_500.py"),
                [],
                None,
                [],
                tail_slack_lines=0,
            )
            self.assertEqual(len(m500.slices), 2)
            self.assertEqual(sum(s.diff_lines for s in m500.slices), 500)
            self.assertTrue(all(s.oversized_hunk and s.diff_lines < 500 for s in m500.slices))


class TestSlicerPacking(unittest.TestCase):
    def _unit(
        self,
        path: str,
        lines: int,
        *,
        oversized: bool = False,
        unit_index: int = 0,
    ):
        from core.slicer_packing import DiffUnit

        return DiffUnit(
            file_path=path,
            old_path=None,
            is_rename=False,
            hunks=[{"file": path, "diff_lines": lines, "lines": []}],
            diff_lines=lines,
            oversized_hunk=oversized,
            unit_index=unit_index,
        )

    def test_extract_high_risk_files_reads_risk_and_risk_labels(self):
        from core.slicer_packing import extract_high_risk_files

        edges = [
            {"source_file": "src/auth/a.py", "target_file": "src/auth/b.py", "risk": "HIGH"},
            {"source_file": "src/pay/c.py", "target_file": "src/pay/d.py", "risk": "critical"},
            {
                "source_file": "src/sec/e.py",
                "target_file": "src/sec/f.py",
                "risk": "LOW",
                "risk_labels": ["CRITICAL"],
            },
            {"source_file": "src/util/g.py", "target_file": "src/util/h.py", "risk": "MEDIUM"},
            {"source_file": "docs/i.md", "target_file": "docs/j.md", "risk": "LOW"},
        ]
        high = extract_high_risk_files(edges)
        self.assertEqual(
            high,
            frozenset(
                {
                    "src/auth/a.py",
                    "src/auth/b.py",
                    "src/pay/c.py",
                    "src/pay/d.py",
                    "src/sec/e.py",
                    "src/sec/f.py",
                }
            ),
        )

    def test_consolidate_buckets_affinity_prefers_deeper_shared_dir(self):
        from core.slicer_packing import consolidate_buckets

        buckets = [
            [self._unit("src/billing/b.py", 100)],
            [self._unit("src/auth/a.py", 100)],
            [self._unit("src/auth/sub/c.py", 80)],
        ]
        # Force billing and auth to stay separate via max_lines=190 so c.py must choose one.
        merged = consolidate_buckets(
            buckets,
            max_files=15,
            max_lines=190,
            tail_slack_lines=0,
            high_risk_files=frozenset(),
        )
        self.assertEqual(len(merged), 2)
        auth_bucket = next(b for b in merged if any(u.file_path == "src/auth/a.py" for u in b))
        self.assertEqual(
            sorted(u.file_path for u in auth_bucket),
            ["src/auth/a.py", "src/auth/sub/c.py"],
        )

    def test_consolidate_buckets_isolates_high_risk_from_unrelated_low_risk(self):
        from core.slicer_packing import consolidate_buckets

        high_files = frozenset({"src/auth/login.py", "src/pay/charge.py"})
        buckets = [
            [self._unit("src/auth/login.py", 120)],
            [self._unit("docs/readme.py", 60)],
            [self._unit("src/auth/helper.py", 60)],
        ]
        merged = consolidate_buckets(
            buckets,
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=high_files,
        )
        auth_bucket = next(b for b in merged if any(u.file_path == "src/auth/login.py" for u in b))
        auth_paths = {u.file_path for u in auth_bucket}
        self.assertIn("src/auth/helper.py", auth_paths)
        self.assertNotIn("docs/readme.py", auth_paths)

        # Two high-risk buckets across different directories may merge together.
        high_only = consolidate_buckets(
            [[self._unit("src/auth/login.py", 120)], [self._unit("src/pay/charge.py", 120)]],
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=high_files,
        )
        self.assertEqual(len(high_only), 1)

    def test_consolidate_buckets_blocks_transitive_high_risk_bypass(self):
        from core.slicer_packing import consolidate_buckets

        # Regression: docs/guide.md + src/api/helper.py merge as low-risk first,
        # then high-risk src/auth/login.py arrives later; it must NOT pull docs/guide.md in.
        high_files = frozenset({"src/auth/login.py"})
        buckets = [
            [self._unit("docs/guide.md", 30)],
            [self._unit("src/api/helper.py", 30)],
            [self._unit("src/auth/login.py", 50)],
        ]
        merged = consolidate_buckets(
            buckets,
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=high_files,
        )
        high_bucket = next(b for b in merged if any(u.file_path == "src/auth/login.py" for u in b))
        self.assertNotIn("docs/guide.md", {u.file_path for u in high_bucket})

        # End-to-end build_slices with high-risk edge to an unmodified file.
        diff = "".join(
            [
                _make_edit_diff("docs/guide.md", added=30),
                _make_edit_diff("src/api/helper.py", added=30),
                _make_edit_diff("src/auth/login.py", added=50),
            ]
        )
        edges = [
            {
                "source_file": "src/auth/login.py",
                "target_file": "src/auth/session.py",
                "weight": 2.0,
                "relation": "CALLS",
                "risk": "HIGH",
            }
        ]
        manifest = build_slices(diff, edges, None, [])
        high_slice = next(s for s in manifest.slices if "src/auth/login.py" in s.files)
        self.assertNotIn("docs/guide.md", high_slice.files)

    def test_consolidate_buckets_allows_small_oversized_tail_but_locks_large_oversized(self):
        from core.slicer_packing import consolidate_buckets

        buckets = [
            [self._unit("src/big.py", 300, oversized=True, unit_index=0)],
            [self._unit("src/big.py", 60, oversized=True, unit_index=1)],
            [self._unit("src/other.py", 100)],
        ]
        merged = consolidate_buckets(
            buckets,
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=frozenset(),
        )
        self.assertEqual(len(merged), 2)
        large_bucket = next(b for b in merged if any(u.diff_lines == 300 for u in b))
        self.assertEqual(len(large_bucket), 1)
        tail_bucket = next(b for b in merged if any(u.diff_lines == 60 for u in b))
        self.assertEqual(sorted(u.file_path for u in tail_bucket), ["src/big.py", "src/other.py"])

    def test_consolidate_buckets_symmetric_tail_slack_absorption(self):
        from core.slicer_packing import consolidate_buckets

        # Both [30, 480] and [480, 30] merge to 510 <= 549.
        m1 = consolidate_buckets(
            [[self._unit("src/a.py", 30)], [self._unit("src/b.py", 480)]],
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=frozenset(),
        )
        self.assertEqual(len(m1), 1)
        self.assertEqual(sum(u.diff_lines for u in m1[0]), 510)

        m2 = consolidate_buckets(
            [[self._unit("src/b.py", 480)], [self._unit("src/a.py", 30)]],
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=frozenset(),
        )
        self.assertEqual(len(m2), 1)
        self.assertEqual(sum(u.diff_lines for u in m2[0]), 510)

        # Two non-tail buckets (260 + 260 = 520 > 499) do NOT consume tail slack.
        m3 = consolidate_buckets(
            [[self._unit("src/a.py", 260)], [self._unit("src/b.py", 260)]],
            max_files=15,
            max_lines=499,
            tail_slack_lines=50,
            high_risk_files=frozenset(),
        )
        self.assertEqual(len(m3), 2)

    def test_build_slices_isolates_root_high_risk_file_from_root_low_risk_and_cross_dir(self):
        diff = "".join(
            [
                _make_edit_diff("setup.py", added=30),
                _make_edit_diff("Makefile", added=20),
                _make_edit_diff("auth.py", added=50),
                _make_edit_diff("src/pay/charge.py", added=50),
            ]
        )
        edges = [
            {
                "source_file": "auth.py",
                "target_file": "src/auth/session.py",
                "weight": 2.0,
                "relation": "CALLS",
                "risk": "HIGH",
            },
            {
                "source_file": "src/pay/charge.py",
                "target_file": "src/pay/ledger.py",
                "weight": 2.0,
                "relation": "CALLS",
                "risk": "CRITICAL",
            },
        ]
        manifest = build_slices(diff, edges, None, [])
        auth_slice = next(s for s in manifest.slices if "auth.py" in s.files)
        charge_slice = next(s for s in manifest.slices if "src/pay/charge.py" in s.files)
        low_root_slice = next(s for s in manifest.slices if "setup.py" in s.files)

        self.assertNotIn("setup.py", auth_slice.files)
        self.assertNotIn("Makefile", auth_slice.files)
        self.assertNotIn("setup.py", charge_slice.files)
        self.assertEqual(sorted(low_root_slice.files), ["Makefile", "setup.py"])
        self.assertEqual(sorted(auth_slice.files), ["auth.py", "src/pay/charge.py"])


if __name__ == "__main__":
    unittest.main()
