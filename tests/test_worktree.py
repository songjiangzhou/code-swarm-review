"""Tests for temporary review worktree lifecycle (core.worktree)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.models import PRInfo, SCMCapabilities, from_dict, to_dict
from core.scm.base import SCMAdapter
from core.worktree import ReviewCheckout, cleanup_checkout, prepare_checkout


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


class _FakeGitFetchAdapter(SCMAdapter):
    """Minimal SCMAdapter backed by local git refs for worktree lifecycle tests."""

    def __init__(self, remote_repo: Path | None = None, *, fixed_sha: str | None = None) -> None:
        self.remote_repo = remote_repo
        self.fixed_sha = fixed_sha
        self.fetch_calls: list[tuple[str, str]] = []

    def capabilities(self) -> SCMCapabilities:
        return SCMCapabilities()

    def get_pr(self, pr_ref: str) -> PRInfo:
        raise NotImplementedError

    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str:
        self.fetch_calls.append((pr_ref, repo_root))
        if self.fixed_sha is not None:
            return self.fixed_sha
        local_ref = f"refs/csr/pr-{pr_ref}"
        assert self.remote_repo is not None
        subprocess.run(
            [
                "git",
                "-C",
                repo_root,
                "fetch",
                str(self.remote_repo),
                f"+refs/heads/pr-branch:{local_ref}",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return _git(Path(repo_root), "rev-parse", local_ref)

    def get_pr_diff(self, pr_ref: str, base_sha: str | None = None, head_sha: str | None = None) -> str:
        raise NotImplementedError

    def list_pr_comments(self, pr_ref: str):
        raise NotImplementedError

    def list_review_threads(self, pr_ref: str):
        raise NotImplementedError

    def post_pr_comment(self, pr_ref: str, body: str, existing_comment_id: str | None = None) -> str:
        raise NotImplementedError

    def post_inline_comments(self, pr_ref: str, commit_sha: str, comments):
        raise NotImplementedError

    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None:
        raise NotImplementedError

    def list_merged_prs(self, target_branch: str, since_iso: str, until_iso: str):
        raise NotImplementedError


def _make_pr_info(
    pr_id: str,
    base_sha: str,
    head_sha: str,
    *,
    number: int | None = None,
) -> PRInfo:
    resolved_number = number if number is not None else (int(pr_id) if pr_id.isdigit() else 0)
    return PRInfo(
        id=pr_id,
        number=resolved_number,
        title="Test PR",
        body="",
        url="https://example.test/org/repo/pull/42",
        state="OPEN",
        is_draft=False,
        author_login="alice",
        base_branch="main",
        head_branch="pr-branch",
        base_sha=base_sha,
        head_sha=head_sha,
    )


class TestWorktreeLifecycle(unittest.TestCase):
    def test_in_place_fast_path_when_clean_head_matches_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "my-project"
            head_sha = _init_repo(repo)
            # Untracked files should not block the fast path (--untracked-files=no).
            (repo / "scratch.tmp").write_text("untracked\n", encoding="utf-8")

            adapter = _FakeGitFetchAdapter(fixed_sha=head_sha)
            pr_info = _make_pr_info("42", head_sha, head_sha)

            checkout = prepare_checkout(str(repo), pr_info, adapter)

            self.assertFalse(checkout.is_temporary)
            self.assertEqual(checkout.repo_root, str(repo))
            self.assertEqual(checkout.checkout_path, str(repo))
            self.assertEqual(checkout.head_sha, head_sha)
            self.assertIsNone(checkout.temp_ref)
            self.assertEqual(checkout.graph_project_name, "my-project")
            self.assertFalse(checkout.keep_worktree)
            self.assertEqual(adapter.fetch_calls, [])

            # Cleanup on non-temporary checkout must be a no-op.
            cleanup_checkout(checkout)
            self.assertTrue((repo / "app.py").exists())
            self.assertTrue((repo / "scratch.tmp").exists())

    def test_dirty_matching_head_uses_temp_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "dirty-repo"
            head_sha = _init_repo(repo)

            # Dirty a tracked file even though HEAD matches pr_info.head_sha.
            (repo / "app.py").write_text("print('local uncommitted edit')\n", encoding="utf-8")

            # Seed refs/csr/pr-42 via a local bare/remote or direct ref update inside adapter.
            remote = Path(tmp) / "remote"
            subprocess.run(
                ["git", "clone", str(repo), str(remote)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )
            _git(remote, "checkout", "-b", "pr-branch")

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_info = _make_pr_info("42", head_sha, head_sha)

            checkout = prepare_checkout(str(repo), pr_info, adapter)

            self.assertTrue(checkout.is_temporary)
            self.assertEqual(adapter.fetch_calls, [("42", str(repo))])
            expected_wt = repo / ".csr" / "worktrees" / f"pr-42-{head_sha[:8]}"
            self.assertEqual(Path(checkout.checkout_path), expected_wt)
            self.assertTrue(expected_wt.is_dir())
            self.assertEqual(checkout.head_sha, head_sha)
            self.assertEqual(checkout.temp_ref, "refs/csr/pr-42")
            self.assertEqual(checkout.graph_project_name, "dirty-repo-csr-pr-42")
            # Temp worktree sees committed PR content, not dirty local edits.
            self.assertEqual((expected_wt / "app.py").read_text(encoding="utf-8"), "print('v1')\n")

            cleanup_checkout(checkout)
            self.assertFalse(expected_wt.exists())
            # User's local dirty tracked edit in repo_root is preserved untouched.
            self.assertEqual(
                (repo / "app.py").read_text(encoding="utf-8"),
                "print('local uncommitted edit')\n",
            )
            ref_check = subprocess.run(
                ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/csr/pr-42"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(ref_check.returncode, 0)

    def test_different_head_creates_temp_worktree_and_cleans_up_without_touching_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin-repo"
            main_sha = _init_repo(remote)
            _git(remote, "checkout", "-b", "pr-branch")
            (remote / "app.py").write_text("print('from PR branch')\n", encoding="utf-8")
            (remote / "feature.py").write_text("def feat(): return 1\n", encoding="utf-8")
            _git(remote, "add", "app.py", "feature.py")
            _git(remote, "commit", "-m", "PR commit")
            pr_sha = _git(remote, "rev-parse", "HEAD")
            _git(remote, "checkout", "main")

            local = Path(tmp) / "workspace"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )
            # Leave an uncommitted edit on main in local workspace to verify safety.
            (local / "app.py").write_text("print('wip on main')\n", encoding="utf-8")

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_info = _make_pr_info("99", main_sha, pr_sha)

            checkout = prepare_checkout(str(local), pr_info, adapter)

            self.assertTrue(checkout.is_temporary)
            self.assertEqual(checkout.head_sha, pr_sha)
            self.assertEqual(checkout.temp_ref, "refs/csr/pr-99")
            self.assertEqual(checkout.graph_project_name, "workspace-csr-pr-99")

            wt_path = Path(checkout.checkout_path)
            self.assertEqual(wt_path, local / ".csr" / "worktrees" / f"pr-99-{pr_sha[:8]}")
            self.assertEqual((wt_path / "app.py").read_text(encoding="utf-8"), "print('from PR branch')\n")
            self.assertEqual((wt_path / "feature.py").read_text(encoding="utf-8"), "def feat(): return 1\n")
            self.assertEqual(_git(wt_path, "rev-parse", "HEAD"), pr_sha)
            # Main repo remained on main with user's WIP intact.
            self.assertEqual(_git(local, "rev-parse", "--abbrev-ref", "HEAD"), "main")
            self.assertEqual(_git(local, "rev-parse", "HEAD"), main_sha)
            self.assertEqual((local / "app.py").read_text(encoding="utf-8"), "print('wip on main')\n")

            cleanup_checkout(checkout)

            self.assertFalse(wt_path.exists())
            worktree_list = _git(local, "worktree", "list", "--porcelain")
            self.assertNotIn("pr-99", worktree_list)
            ref_check = subprocess.run(
                ["git", "-C", str(local), "show-ref", "--verify", "--quiet", "refs/csr/pr-99"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertNotEqual(ref_check.returncode, 0)
            self.assertEqual((local / "app.py").read_text(encoding="utf-8"), "print('wip on main')\n")

    def test_stale_worktree_pruned_and_recreated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin-repo"
            main_sha = _init_repo(remote)
            _git(remote, "checkout", "-b", "pr-branch")
            (remote / "app.py").write_text("print('pr v2')\n", encoding="utf-8")
            _git(remote, "add", "app.py")
            _git(remote, "commit", "-m", "PR commit")
            pr_sha = _git(remote, "rev-parse", "HEAD")
            _git(remote, "checkout", "main")

            local = Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )

            stale_wt = local / ".csr" / "worktrees" / f"pr-7-{pr_sha[:8]}"

            # Case 1: Orphaned directory on disk (not registered in git worktree metadata).
            stale_wt.mkdir(parents=True, exist_ok=True)
            (stale_wt / "leftover.txt").write_text("crashed run", encoding="utf-8")

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_info = _make_pr_info("7", main_sha, pr_sha)
            checkout = prepare_checkout(str(local), pr_info, adapter)

            self.assertTrue(stale_wt.is_dir())
            self.assertFalse((stale_wt / "leftover.txt").exists())
            self.assertEqual((stale_wt / "app.py").read_text(encoding="utf-8"), "print('pr v2')\n")

            # Case 2: Registered worktree deleted manually on disk (stale admin entry),
            # and Case 3: Registered worktree still present from an earlier run.
            (stale_wt / "dirty_from_crash.txt").write_text("stale", encoding="utf-8")
            checkout2 = prepare_checkout(str(local), pr_info, adapter)
            self.assertFalse((stale_wt / "dirty_from_crash.txt").exists())
            self.assertEqual(_git(stale_wt, "rev-parse", "HEAD"), pr_sha)

            # Delete directory manually without git worktree remove, leaving stale git metadata.
            shutil.rmtree(stale_wt)
            checkout3 = prepare_checkout(str(local), pr_info, adapter)
            self.assertTrue(stale_wt.is_dir())
            self.assertEqual(_git(stale_wt, "rev-parse", "HEAD"), pr_sha)

            cleanup_checkout(checkout3)
            self.assertEqual(checkout.checkout_path, checkout2.checkout_path)

    def test_keep_worktree_preserves_temp_worktree_and_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin-repo"
            main_sha = _init_repo(remote)
            _git(remote, "checkout", "-b", "pr-branch")
            (remote / "app.py").write_text("print('keep me')\n", encoding="utf-8")
            _git(remote, "add", "app.py")
            _git(remote, "commit", "-m", "PR commit")
            pr_sha = _git(remote, "rev-parse", "HEAD")
            _git(remote, "checkout", "main")

            local = Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_info = _make_pr_info("12", main_sha, pr_sha)
            checkout = prepare_checkout(str(local), pr_info, adapter, keep_worktree=True)

            self.assertTrue(checkout.keep_worktree)
            cleanup_checkout(checkout)

            self.assertTrue(Path(checkout.checkout_path).is_dir())
            ref_check = subprocess.run(
                ["git", "-C", str(local), "show-ref", "--verify", "--quiet", "refs/csr/pr-12"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(ref_check.returncode, 0)

            # Force cleanup if keep_worktree flipped to False after inspection.
            checkout.keep_worktree = False
            cleanup_checkout(checkout)
            self.assertFalse(Path(checkout.checkout_path).exists())

    def test_review_checkout_serialization_roundtrip(self) -> None:
        checkout = ReviewCheckout(
            repo_root="/tmp/repo",
            checkout_path="/tmp/repo/.csr/worktrees/pr-42-deadbeef",
            head_sha="deadbeef" * 5,
            is_temporary=True,
            temp_ref="refs/csr/pr-42",
            graph_project_name="repo-csr-pr-42",
            keep_worktree=True,
        )
        raw = to_dict(checkout)
        self.assertEqual(raw, checkout.to_dict())
        self.assertEqual(ReviewCheckout.from_dict(raw), checkout)
        self.assertEqual(from_dict(ReviewCheckout, raw), checkout)

    def test_graphql_node_id_uses_pr_number_and_intranet_id_uses_string_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin-repo"
            main_sha = _init_repo(remote)
            _git(remote, "checkout", "-b", "pr-branch")
            (remote / "app.py").write_text("print('graphql pr')\n", encoding="utf-8")
            _git(remote, "add", "app.py")
            _git(remote, "commit", "-m", "PR commit")
            pr_sha = _git(remote, "rev-parse", "HEAD")
            _git(remote, "checkout", "main")

            local = Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_graphql = _make_pr_info("PR_kwDOABC123", main_sha, pr_sha, number=42)
            checkout = prepare_checkout(str(local), pr_graphql, adapter)

            self.assertEqual(adapter.fetch_calls[-1], ("42", str(local)))
            self.assertEqual(checkout.temp_ref, "refs/csr/pr-42")
            self.assertEqual(checkout.graph_project_name, "repo-csr-pr-42")
            self.assertEqual(
                Path(checkout.checkout_path),
                local / ".csr" / "worktrees" / f"pr-42-{pr_sha[:8]}",
            )
            cleanup_checkout(checkout)

            # Intranet / non-numeric ID with number=0 falls back to pr_info.id (including '_').
            pr_intranet = _make_pr_info("MR_intranet_7", main_sha, pr_sha, number=0)
            checkout2 = prepare_checkout(str(local), pr_intranet, adapter)
            self.assertEqual(adapter.fetch_calls[-1], ("MR_intranet_7", str(local)))
            self.assertEqual(checkout2.temp_ref, "refs/csr/pr-MR_intranet_7")
            self.assertEqual(checkout2.graph_project_name, "repo-csr-pr-MR_intranet_7")
            self.assertEqual(
                Path(checkout2.checkout_path),
                local / ".csr" / "worktrees" / f"pr-MR_intranet_7-{pr_sha[:8]}",
            )
            cleanup_checkout(checkout2)

    def test_corrupted_registered_worktree_with_deleted_git_file_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin-repo"
            main_sha = _init_repo(remote)
            _git(remote, "checkout", "-b", "pr-branch")
            (remote / "app.py").write_text("print('corrupt recovery')\n", encoding="utf-8")
            _git(remote, "add", "app.py")
            _git(remote, "commit", "-m", "PR commit")
            pr_sha = _git(remote, "rev-parse", "HEAD")
            _git(remote, "checkout", "main")

            local = Path(tmp) / "repo"
            subprocess.run(
                ["git", "clone", "--branch", "main", str(remote), str(local)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )

            adapter = _FakeGitFetchAdapter(remote_repo=remote)
            pr_info = _make_pr_info("15", main_sha, pr_sha, number=15)
            checkout = prepare_checkout(str(local), pr_info, adapter, keep_worktree=True)
            wt_path = Path(checkout.checkout_path)
            self.assertTrue((wt_path / ".git").is_file())

            # Corrupt registered worktree by deleting its .git pointer file while dir remains.
            (wt_path / ".git").unlink()
            checkout_recreated = prepare_checkout(str(local), pr_info, adapter)
            self.assertTrue((wt_path / ".git").is_file())
            self.assertEqual(_git(wt_path, "rev-parse", "HEAD"), pr_sha)

            # Corrupt again and verify cleanup_checkout removes dir and prunes admin entry.
            (wt_path / ".git").unlink()
            cleanup_checkout(checkout_recreated)
            self.assertFalse(wt_path.exists())
            worktree_list = _git(local, "worktree", "list", "--porcelain")
            self.assertNotIn("pr-15", worktree_list)

    def test_validation_rejects_path_traversal_and_invalid_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            head_sha = _init_repo(repo)
            other_sha = "0" * 40

            for bad_id in [
                "",
                "42\n",
                "42\r",
                "..",
                "../evil",
                "foo/bar",
                "foo\\bar",
                "a..b",
                "-42",
                "42.lock",
                "42.",
            ]:
                adapter = _FakeGitFetchAdapter(fixed_sha=head_sha)
                pr_info = _make_pr_info(bad_id, head_sha, other_sha, number=0)
                with self.assertRaises(ValueError, msg=f"Expected ValueError for id={bad_id!r}"):
                    prepare_checkout(str(repo), pr_info, adapter)

            for bad_sha in ["", "   ", "-detach", "abc/def", "a..b", "head:main"]:
                adapter = _FakeGitFetchAdapter(fixed_sha=bad_sha)
                pr_info = _make_pr_info("42", head_sha, other_sha)
                with self.assertRaises(ValueError, msg=f"Expected ValueError for sha={bad_sha!r}"):
                    prepare_checkout(str(repo), pr_info, adapter)

    def test_cleanup_never_touches_repo_root_if_misconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            head_sha = _init_repo(repo)
            bad_checkout = ReviewCheckout(
                repo_root=str(repo),
                checkout_path=str(repo),
                head_sha=head_sha,
                is_temporary=True,
                temp_ref="refs/csr/pr-42",
                graph_project_name="repo",
                keep_worktree=False,
            )
            with self.assertRaises(ValueError):
                cleanup_checkout(bad_checkout)
            self.assertTrue((repo / "app.py").exists())


if __name__ == "__main__":
    unittest.main()
