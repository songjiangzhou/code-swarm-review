"""Unit tests for L1 core/git_ops.py same-base tree diff helper."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.git_ops import compute_same_base_tree_diff
from core.slicer import parse_unified_diff


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_git_env(),
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "app.py", "README.md")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class TestComputeSameBaseTreeDiff(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, _clean_git_env(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_base_rewritten_branch_returns_exact_tree_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)

            # Round 1 commit on feature branch
            _git(repo, "checkout", "-b", "feat/demo")
            (repo / "app.py").write_text(
                "def greet(name):\n    return name['v']\n", encoding="utf-8"
            )
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: add greet arg")
            old_head = _git(repo, "rev-parse", "HEAD")

            # Round 2 rewritten commit off the same base_sha (simulating amend/fixup + rebase -i)
            _git(repo, "checkout", "-B", "feat/demo", base_sha)
            (repo / "app.py").write_text(
                "def greet(name):\n    return name.get('v', '')\n", encoding="utf-8"
            )
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: add greet arg safely")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("-    return name['v']", diff_text)
            self.assertIn("+    return name.get('v', '')", diff_text)
            self.assertNotIn("README.md", diff_text)

            # Even if main advances independently, merge-base for both heads is still base_sha
            _git(repo, "checkout", "main")
            (repo / "README.md").write_text("# Demo\n\nMain update\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs: advance main")
            main_v2 = _git(repo, "rev-parse", "HEAD")

            diff_text_v2, reason_v2 = compute_same_base_tree_diff(
                str(repo), main_v2, old_head, new_head
            )
            self.assertIsNone(reason_v2)
            self.assertEqual(diff_text_v2, diff_text)

    def test_same_base_empty_tree_change_returns_empty_string(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)

            _git(repo, "checkout", "-b", "feat/reword")
            (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: first wording")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "commit", "--amend", "-m", "feat: cleaner wording")
            new_head = _git(repo, "rev-parse", "HEAD")
            self.assertNotEqual(old_head, new_head)

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertEqual(diff_text, "")

    def test_same_base_behind_reset_returns_reverse_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)

            _git(repo, "checkout", "-b", "feat/reset")
            (repo / "app.py").write_text("def greet():\n    return 'v1'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: v1")
            c1_sha = _git(repo, "rev-parse", "HEAD")

            (repo / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: v2")
            c2_sha = _git(repo, "rev-parse", "HEAD")

            # Author resets back to c1_sha (new_head is behind old_head)
            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, c2_sha, c1_sha
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("-    return 'v2'", diff_text)
            self.assertIn("+    return 'v1'", diff_text)

    def test_rebased_onto_newer_main_returns_none_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo)

            _git(repo, "checkout", "-b", "feat/rebased")
            (repo / "app.py").write_text("def greet():\n    return 'v1'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: v1")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "main")
            (repo / "README.md").write_text("# Demo\n\nUpstream change\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs: upstream")
            main_v2 = _git(repo, "rev-parse", "HEAD")

            # Rebase feature branch onto main_v2
            _git(repo, "checkout", "-B", "feat/rebased", main_v2)
            (repo / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: v2 on new main")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), main_v2, old_head, new_head
            )
            self.assertIsNone(diff_text)
            self.assertIsNotNone(reason)
            assert reason is not None
            self.assertIn("merge-base changed", reason)

    def test_missing_local_commit_and_unrelated_history_return_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)
            missing_sha = "f" * 40

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, missing_sha, base_sha
            )
            self.assertIsNone(diff_text)
            self.assertIsNotNone(reason)
            assert reason is not None
            self.assertIn("missing local commit", reason)

            # Unrelated orphan history
            _git(repo, "checkout", "--orphan", "orphan-branch")
            _git(repo, "rm", "-rf", ".")
            (repo / "orphan.txt").write_text("orphan\n", encoding="utf-8")
            _git(repo, "add", "orphan.txt")
            _git(repo, "commit", "-m", "orphan root")
            orphan_sha = _git(repo, "rev-parse", "HEAD")

            diff_text2, reason2 = compute_same_base_tree_diff(
                str(repo), base_sha, orphan_sha, base_sha
            )
            self.assertIsNone(diff_text2)
            self.assertIsNotNone(reason2)
            assert reason2 is not None
            self.assertIn("merge-base unavailable", reason2)

    def test_invalid_sha_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)
            for bad in ("", "--ext-diff", "not-a-sha", "abc123", "g" * 40):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        compute_same_base_tree_diff(str(repo), bad, base_sha, base_sha)
                    with self.assertRaises(ValueError):
                        compute_same_base_tree_diff(str(repo), base_sha, bad, base_sha)
                    with self.assertRaises(ValueError):
                        compute_same_base_tree_diff(str(repo), base_sha, base_sha, bad)

    def test_ignores_external_diff_driver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)
            _git(repo, "config", "diff.external", "/bin/false")

            _git(repo, "checkout", "-b", "feat/extdiff")
            (repo / "app.py").write_text("def greet():\n    return 'a'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: a")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "-B", "feat/extdiff", base_sha)
            (repo / "app.py").write_text("def greet():\n    return 'b'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: b")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("diff --git a/app.py b/app.py", diff_text)
            self.assertIn("+    return 'b'", diff_text)

    def test_ignores_noprefix_custom_prefix_and_textconv_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)
            _git(repo, "config", "diff.noprefix", "true")
            _git(repo, "config", "diff.srcPrefix", "x/")
            _git(repo, "config", "diff.dstPrefix", "y/")
            _git(repo, "config", "diff.fakeconv.textconv", "/bin/false")

            _git(repo, "checkout", "-b", "feat/prefix-textconv")
            (repo / ".gitattributes").write_text("*.py diff=fakeconv\n", encoding="utf-8")
            (repo / "app.py").write_text("def greet():\n    return 'a'\n", encoding="utf-8")
            _git(repo, "add", ".gitattributes", "app.py")
            _git(repo, "commit", "-m", "feat: a with textconv attr")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "-B", "feat/prefix-textconv", base_sha)
            (repo / ".gitattributes").write_text("*.py diff=fakeconv\n", encoding="utf-8")
            (repo / "app.py").write_text("def greet():\n    return 'b'\n", encoding="utf-8")
            _git(repo, "add", ".gitattributes", "app.py")
            _git(repo, "commit", "-m", "feat: b with textconv attr")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("diff --git a/app.py b/app.py", diff_text)
            self.assertIn("--- a/app.py", diff_text)
            self.assertIn("+++ b/app.py", diff_text)
            self.assertIn("+    return 'b'", diff_text)

    def test_non_utf8_file_content_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)

            _git(repo, "checkout", "-b", "feat/nonutf8")
            (repo / "latin.txt").write_bytes(b"line1\n")
            _git(repo, "add", "latin.txt")
            _git(repo, "commit", "-m", "feat: init latin")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "-B", "feat/nonutf8", base_sha)
            (repo / "latin.txt").write_bytes(b"line1\nprefix\xff\xfesuffix\n")
            _git(repo, "add", "latin.txt")
            _git(repo, "commit", "-m", "feat: add non-utf8 bytes")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("diff --git a/latin.txt b/latin.txt", diff_text)

    def test_multiple_merge_bases_returns_none_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            root = _init_repo(repo)

            # Create two divergent commits A and B off root.
            _git(repo, "checkout", "-b", "branch-a", root)
            (repo / "a.txt").write_text("a1\n", encoding="utf-8")
            _git(repo, "add", "a.txt")
            _git(repo, "commit", "-m", "commit A")
            commit_a = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "-b", "branch-b", root)
            (repo / "b.txt").write_text("b1\n", encoding="utf-8")
            _git(repo, "add", "b.txt")
            _git(repo, "commit", "-m", "commit B")
            commit_b = _git(repo, "rev-parse", "HEAD")

            # Criss-cross merge: main merges A into B; feature merges B into A -> two merge-bases (A and B).
            _git(repo, "checkout", "-B", "main", commit_b)
            _git(repo, "merge", "--no-ff", commit_a, "-m", "merge A into main")
            main_head = _git(repo, "rev-parse", "HEAD")

            # Test both ancestors (A and B) as round-1 base so whichever single ancestor
            # plain `git merge-base` picks would falsely match without `--all`.
            for branch_idx, anchor in enumerate((commit_a, commit_b)):
                _git(repo, "checkout", "-B", f"feat/criss-cross-{branch_idx}", anchor)
                (repo / "app.py").write_text(
                    f"def greet():\n    return 'r1-{branch_idx}'\n", encoding="utf-8"
                )
                _git(repo, "add", "app.py")
                _git(repo, "commit", "-m", f"feat: r1-{branch_idx}")
                old_head = _git(repo, "rev-parse", "HEAD")

                other = commit_b if anchor == commit_a else commit_a
                _git(repo, "merge", "--no-ff", other, "-m", f"merge other into feat-{branch_idx}")
                new_head = _git(repo, "rev-parse", "HEAD")

                mbs = _git(repo, "merge-base", "--all", main_head, new_head).splitlines()
                self.assertGreater(len(mbs), 1)

                diff_text, reason = compute_same_base_tree_diff(
                    str(repo), main_head, old_head, new_head
                )
                self.assertIsNone(diff_text)
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn("multiple merge-bases", reason)

    def test_reverted_file_to_base_is_excluded_from_tree_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            base_sha = _init_repo(repo)

            # Round 1 modifies app.py, README.md, and adds temp.py.
            _git(repo, "checkout", "-b", "feat/revert-check")
            (repo / "app.py").write_text("def greet():\n    return 'v1'\n", encoding="utf-8")
            (repo / "README.md").write_text("# Modified\n", encoding="utf-8")
            (repo / "temp.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", "app.py", "README.md", "temp.py")
            _git(repo, "commit", "-m", "feat: r1")
            old_head = _git(repo, "rev-parse", "HEAD")

            # Round 2 keeps app.py changed (v2), reverts README.md to base_sha, removes temp.py.
            _git(repo, "checkout", "-B", "feat/revert-check", base_sha)
            (repo / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "feat: r2")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("diff --git a/app.py b/app.py", diff_text)
            self.assertIn("+    return 'v2'", diff_text)
            self.assertNotIn("README.md", diff_text)
            self.assertNotIn("temp.py", diff_text)

            # Reverting ALL files back to base_sha must return empty string (never fallback full diff).
            _git(repo, "checkout", "-B", "feat/revert-check", base_sha)
            _git(repo, "commit", "--allow-empty", "-m", "chore: empty reverted branch")
            all_reverted_head = _git(repo, "rev-parse", "HEAD")
            empty_diff, empty_reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, all_reverted_head
            )
            self.assertIsNone(empty_reason)
            self.assertEqual(empty_diff, "")

    def test_submodule_diff_uses_short_format_even_with_log_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sub = Path(tmp) / "sub"
            sub.mkdir(parents=True, exist_ok=True)
            _git(sub, "init", "-b", "main")
            _git(sub, "config", "user.name", "Test User")
            _git(sub, "config", "user.email", "test@example.com")
            (sub / "lib.txt").write_text("v1\n", encoding="utf-8")
            _git(sub, "add", "lib.txt")
            _git(sub, "commit", "-m", "sub v1")
            sub_v1 = _git(sub, "rev-parse", "HEAD")

            (sub / "lib.txt").write_text("v2\n", encoding="utf-8")
            _git(sub, "add", "lib.txt")
            _git(sub, "commit", "-m", "sub v2")
            sub_v2 = _git(sub, "rev-parse", "HEAD")

            (sub / "lib.txt").write_text("v3\n", encoding="utf-8")
            _git(sub, "add", "lib.txt")
            _git(sub, "commit", "-m", "sub v3")
            sub_v3 = _git(sub, "rev-parse", "HEAD")

            repo = Path(tmp) / "repo"
            _init_repo(repo)
            _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub), "deps/sub")
            _git(repo / "deps/sub", "checkout", sub_v1)
            _git(repo, "add", ".gitmodules", "deps/sub")
            _git(repo, "commit", "-m", "add submodule at v1")
            base_sha = _git(repo, "rev-parse", "HEAD")

            # Configure diff.submodule=log which breaks unified diff parsing without --submodule=short.
            _git(repo, "config", "diff.submodule", "log")

            _git(repo, "checkout", "-b", "feat/sub")
            _git(repo / "deps/sub", "checkout", sub_v2)
            _git(repo, "add", "deps/sub")
            _git(repo, "commit", "-m", "bump sub to v2")
            old_head = _git(repo, "rev-parse", "HEAD")

            _git(repo, "checkout", "-B", "feat/sub", base_sha)
            _git(repo / "deps/sub", "checkout", sub_v3)
            _git(repo, "add", "deps/sub")
            _git(repo, "commit", "-m", "bump sub to v3")
            new_head = _git(repo, "rev-parse", "HEAD")

            diff_text, reason = compute_same_base_tree_diff(
                str(repo), base_sha, old_head, new_head
            )
            self.assertIsNone(reason)
            self.assertIsNotNone(diff_text)
            assert diff_text is not None
            self.assertIn("diff --git a/deps/sub b/deps/sub", diff_text)
            parsed = parse_unified_diff(diff_text)
            self.assertEqual([fd.path for fd in parsed], ["deps/sub"])

    def test_clean_git_env_strips_host_git_variables(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GIT_DIR": "/nonexistent/.git",
                "GIT_WORK_TREE": "/nonexistent",
                "KEEP_ME": "yes",
            },
            clear=False,
        ):
            cleaned = _clean_git_env()
            self.assertNotIn("GIT_DIR", cleaned)
            self.assertNotIn("GIT_WORK_TREE", cleaned)
            self.assertEqual(cleaned.get("KEEP_ME"), "yes")


if __name__ == "__main__":
    unittest.main()
