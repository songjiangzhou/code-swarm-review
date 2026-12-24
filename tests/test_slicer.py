import unittest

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


class TestBuildSlices(unittest.TestCase):
    def test_hard_invariants_max_10_files_and_under_500_lines_across_25_files(self):
        # Case 1: 25 small files -> constrained by max_files=10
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
        self.assertEqual(len(manifest_small.slices), 3)
        self.assertEqual(manifest_small.total_diff_lines, 25 * 8)
        self.assertEqual(
            sum(s.diff_lines for s in manifest_small.slices),
            manifest_small.total_diff_lines,
        )
        all_files_small = set()
        for s in manifest_small.slices:
            self.assertGreaterEqual(len(s.files), 1)
            self.assertLessEqual(len(s.files), 10)
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLess(s.diff_lines, 500)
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
            self.assertLessEqual(len(s.files), 10)
            self.assertGreaterEqual(s.diff_lines, 1)
            self.assertLess(s.diff_lines, 500)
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

    def test_exact_boundary_499_not_split_500_split(self):
        diff_499 = _make_new_file_diff("src/exact.py", 499)
        m499 = build_slices(diff_499, [], None, [])
        self.assertEqual(len(m499.slices), 1)
        self.assertEqual(m499.slices[0].diff_lines, 499)
        self.assertFalse(m499.slices[0].oversized_hunk)

        diff_500 = _make_new_file_diff("src/exact.py", 500)
        m500 = build_slices(diff_500, [], None, [])
        self.assertEqual(len(m500.slices), 2)
        for s in m500.slices:
            self.assertLess(s.diff_lines, 500)
            self.assertTrue(s.oversized_hunk)
        self.assertEqual(sum(s.diff_lines for s in m500.slices), 500)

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


if __name__ == "__main__":
    unittest.main()
