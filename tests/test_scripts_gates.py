"""Self-tests for pure-Python gate scripts, Git hooks, and CI workflow contracts."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check as check_script  # noqa: E402
import check_pr_commits  # noqa: E402
import check_pr_docs  # noqa: E402
import install_hooks  # noqa: E402
import verify as verify_script  # noqa: E402
import wiki_index  # noqa: E402


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


class TestWikiIndexAndPrDocs(unittest.TestCase):
    def test_wiki_index_write_and_check_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiki_dir = Path(tmp) / "docs" / "wiki"
            wiki_dir.mkdir(parents=True)
            (wiki_dir / "alpha.md").write_text(
                "---\n"
                "title: Alpha Engine\n"
                "category: 核心引擎\n"
                "summary: Deterministic slicing overview\n"
                "---\n\n# Alpha\n",
                encoding="utf-8",
            )
            res_write = wiki_index.sync_wiki_index(wiki_dir, check=False)
            self.assertTrue(res_write.ok, res_write.errors)
            self.assertTrue(res_write.changed)
            self.assertTrue((wiki_dir / "index.md").is_file())

            res_check = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertTrue(res_check.ok, res_check.errors)
            self.assertFalse(res_check.changed)

            # Corrupt index and ensure --check fails
            (wiki_dir / "index.md").write_text("# stale\n", encoding="utf-8")
            res_stale = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertFalse(res_stale.ok)

    def test_wiki_index_rejects_forbidden_keys_and_subdirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiki_dir = Path(tmp) / "docs" / "wiki"
            (wiki_dir / "nested").mkdir(parents=True)
            (wiki_dir / "bad.md").write_text(
                "---\n"
                "title: Bad\n"
                "category: 核心引擎\n"
                "summary: Has forbidden key\n"
                "updated: 2026-12-24\n"
                "---\n\nBody\n",
                encoding="utf-8",
            )
            res = wiki_index.sync_wiki_index(wiki_dir, check=True)
            self.assertFalse(res.ok)
            joined = "\n".join(res.errors)
            self.assertIn("子目录", joined)
            self.assertIn("updated", joined)

    def test_evaluate_wiki_health_catches_broken_links_and_changelog_outside_fence(self) -> None:
        page_content = (
            "---\n"
            "title: Sample\n"
            "category: 核心引擎\n"
            "summary: Summary\n"
            "---\n\n"
            "```md\n## Changelog\n[not-a-link](./missing-in-fence.md)\n```\n\n"
            "See [real-missing](./does-not-exist.md).\n\n"
            "## 变更日志\n- bad\n"
        )
        expected_index = wiki_index.render_wiki_index(
            [wiki_index.WikiPageMeta("sample.md", "Sample", "核心引擎", "Summary")]
        )
        res = check_pr_docs.evaluate_wiki_health(
            wiki_files={"sample.md": page_content, "index.md": expected_index},
            repo_files={
                "docs/wiki/sample.md",
                "docs/wiki/index.md",
                "docs/intranet-adapter-guide.md",
                "README.md",
                "skills/csr-swarm-review/SKILL.md",
                "skills/csr-review-feedback-sync/SKILL.md",
                "skills/csr-pr-comment-resolver/SKILL.md",
            },
        )
        self.assertFalse(res.ok)
        joined = "\n".join(res.violations)
        self.assertIn("does-not-exist.md", joined)
        self.assertNotIn("missing-in-fence.md", joined)
        self.assertIn("集中式历史小节", joined)

    def test_evaluate_pr_docs_zero_residue_and_draft_rfc_modes(self) -> None:
        valid_page = (
            "---\n"
            "title: Core\n"
            "category: 核心引擎\n"
            "summary: Core summary\n"
            "---\n\nBody\n"
        )
        idx = wiki_index.render_wiki_index(
            [wiki_index.WikiPageMeta("core.md", "Core", "核心引擎", "Core summary")]
        )
        base_repo_files = {
            "docs/wiki/core.md",
            "docs/wiki/index.md",
            "docs/intranet-adapter-guide.md",
            "README.md",
            "skills/csr-swarm-review/SKILL.md",
            "skills/csr-review-feedback-sync/SKILL.md",
            "skills/csr-pr-comment-resolver/SKILL.md",
        }
        spec_path = "docs/superpowers/specs/2026-12-25-rfc.md"
        draft_spec = "---\nstatus: draft-rfc\n---\n\n# Draft\n"

        # Strict mode rejects residue
        strict = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=False,
        )
        self.assertFalse(strict.ok)

        # Draft RFC passes when only spec changed
        rfc_ok = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=True,
        )
        self.assertTrue(rfc_ok.ok, rfc_ok.violations)
        self.assertEqual(rfc_ok.draft_rfcs, [spec_path])

        # Draft RFC fails if code changed concurrently
        rfc_with_code = check_pr_docs.evaluate_pr_docs(
            wiki_files={"core.md": valid_page, "index.md": idx},
            repo_files=base_repo_files | {spec_path},
            all_tracked_files=sorted(base_repo_files | {spec_path}),
            changed_files=[spec_path, "core/cli.py"],
            spec_contents={spec_path: draft_spec},
            allow_draft_rfc=True,
        )
        self.assertFalse(rfc_with_code.ok)


class TestPrCommitsHygiene(unittest.TestCase):
    def test_clean_independent_commits_pass(self) -> None:
        commits = [
            check_pr_commits.PrCommit("a" * 40, "feat(core): add git ops", 1, ("core/git_ops.py",)),
            check_pr_commits.PrCommit("b" * 40, "docs(wiki): add wiki pages", 1, ("docs/wiki/a.md",)),
        ]
        res = check_pr_commits.analyze_pr_commits(commits)
        self.assertTrue(res.ok, res.violations)

    def test_detects_process_merge_self_fix_and_overflow(self) -> None:
        commits = [
            check_pr_commits.PrCommit("1" * 40, "wip: draft", 1, ("core/a.py",)),
            check_pr_commits.PrCommit("2" * 40, "Merge branch 'main'", 2, ("core/b.py",)),
            check_pr_commits.PrCommit("3" * 40, "fix(core): patch typo", 1, ("core/a.py",)),
            check_pr_commits.PrCommit("4" * 40, "feat(core): tweak a", 1, ("core/a.py",)),
            check_pr_commits.PrCommit("5" * 40, "feat(core): tweak c", 1, ("core/c.py",)),
            check_pr_commits.PrCommit("6" * 40, "chore(ci): update", 1, (".github/workflows/ci.yml",)),
        ]
        res = check_pr_commits.analyze_pr_commits(commits)
        self.assertFalse(res.ok)
        codes = {v.code for v in res.violations}
        self.assertTrue(
            {
                "process_prefix",
                "merge_commit",
                "self_fix_commit",
                "non_independent_commits",
                "too_many_commits",
            }.issubset(codes)
        )


class TestVerifyStampAndHooks(unittest.TestCase):
    def test_verify_stamp_only_writes_on_clean_matching_tree(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, _clean_git_env(), clear=True
        ):
            repo = Path(tmp)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "feat: init")

            tree_sha = verify_script.current_head_tree(repo)
            self.assertTrue(verify_script.is_working_tree_clean(repo))

            # Clean write succeeds
            stamp = verify_script.write_verify_stamp(repo, expected_tree=tree_sha, started_clean=True)
            self.assertIsNotNone(stamp)
            assert stamp is not None
            self.assertEqual(stamp.read_text(encoding="utf-8").strip(), tree_sha)

            # Dirty working tree refuses to write
            (repo / "dirty.txt").write_text("x\n", encoding="utf-8")
            self.assertIsNone(
                verify_script.write_verify_stamp(repo, expected_tree=tree_sha, started_clean=True)
            )

    def test_install_hooks_and_hook_shell_syntax(self) -> None:
        from unittest import mock

        for hook_name in ("pre-commit", "pre-push"):
            hook_path = SCRIPTS_DIR / "git-hooks" / hook_name
            self.assertTrue(hook_path.is_file(), f"Missing {hook_path}")
            self.assertTrue(os.access(hook_path, os.X_OK), f"Hook not executable: {hook_path}")
            proc = subprocess.run(["bash", "-n", str(hook_path)], check=False)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {hook_path}")

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, _clean_git_env(), clear=True
        ):
            repo = Path(tmp)
            _git(repo, "init", "-b", "main")
            hooks_dir = repo / "scripts" / "git-hooks"
            hooks_dir.mkdir(parents=True)
            for name in ("pre-commit", "pre-push"):
                (hooks_dir / name).write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            install_hooks.install_hooks(repo)
            configured = _git(repo, "config", "--get", "core.hooksPath")
            self.assertEqual(configured, "scripts/git-hooks")

    def test_scripts_stdlib_only_and_ci_budget_contract(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        local_script_mods = {p.stem for p in SCRIPTS_DIR.glob("*.py")}
        for py_file in sorted(SCRIPTS_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=py_file.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertIn(
                            top,
                            stdlib | local_script_mods | {"core"},
                            f"Non-stdlib import {alias.name} in scripts/{py_file.name}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertIn(
                        top,
                        stdlib | local_script_mods | {"core"},
                        f"Non-stdlib import {node.module} in scripts/{py_file.name}",
                    )

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("ubuntu-latest", ci_text)
        self.assertNotIn("astral-sh/setup-ruff", ci_text)
        self.assertIn("pip install --disable-pip-version-check ruff", ci_text)
        self.assertIn("include-hidden-files: true", ci_text)
        self.assertIn("github.event.pull_request.head.sha", ci_text)
        runs_on = re.findall(r"runs-on:\s*(\S+)", ci_text)
        timeouts = re.findall(r"timeout-minutes:\s*(\d+)", ci_text)
        self.assertEqual(len(runs_on), 5)
        self.assertTrue(all(r == "ubuntu-24.04" for r in runs_on), runs_on)
        self.assertEqual(len(timeouts), 5)
        self.assertTrue(all(int(t) <= 3 for t in timeouts), timeouts)
        for job in (
            "architecture-and-skill-guards:",
            "docs-and-wiki:",
            "pr-commits:",
            "core-tests:",
            "python-310-compat:",
        ):
            self.assertIn(job, ci_text)

    def test_pr_docs_numbered_history_query_dir_links_and_missing_base_fail_closed(self) -> None:
        page_content = (
            "---\n"
            "title: Guide\n"
            "category: 架构与治理\n"
            "summary: Guide summary\n"
            "---\n\n"
            "See [dir](../../skills/csr-swarm-review/) and [query](../../README.md?plain=1#top).\n\n"
            "## 6. 变更日志\n- bad\n"
        )
        idx = wiki_index.render_wiki_index(
            [wiki_index.WikiPageMeta("guide.md", "Guide", "架构与治理", "Guide summary")]
        )
        repo_files = {
            "docs/wiki/guide.md",
            "docs/wiki/index.md",
            "docs/intranet-adapter-guide.md",
            "README.md",
            "skills/csr-swarm-review/SKILL.md",
            "skills/csr-review-feedback-sync/SKILL.md",
            "skills/csr-pr-comment-resolver/SKILL.md",
        }
        health = check_pr_docs.evaluate_wiki_health(
            wiki_files={"guide.md": page_content, "index.md": idx},
            repo_files=repo_files,
        )
        self.assertFalse(health.ok)
        joined = "\n".join(health.violations)
        self.assertIn("集中式历史小节", joined)
        self.assertNotIn("断链", joined)

        spec_path = "docs/superpowers/specs/2026-12-25-rfc.md"
        fail_closed = check_pr_docs.evaluate_pr_docs(
            wiki_files={"guide.md": page_content.replace("## 6. 变更日志\n- bad\n", ""), "index.md": idx},
            repo_files=repo_files | {spec_path},
            all_tracked_files=sorted(repo_files | {spec_path}),
            changed_files=[],
            spec_contents={spec_path: "---\nstatus: draft-rfc\n---\n\n# Draft\n"},
            allow_draft_rfc=True,
            base_resolution_error="missing base ref",
        )
        self.assertFalse(fail_closed.ok)
        self.assertIn("missing base ref", "\n".join(fail_closed.violations))

    def test_arch_guards_implicit_parent_and_tokenize_escape_hatches(self) -> None:
        from tests.arch.test_architecture_guards import (
            _count_escape_hatches,
            _resolve_internal_imports,
        )

        tree = ast.parse("from core.scm.base import SCMAdapter\n")
        resolved = {m for m, _ in _resolve_internal_imports(REPO_ROOT / "core/models.py", tree)}
        self.assertIn("core.scm", resolved)
        self.assertIn("core.scm.base", resolved)

        # String literal containing a noqa marker must not be counted; real comments must be counted
        src = (
            'msg = "not a hatch # noqa: F401 # type: ignore"\n'
            "x = 1  # ruff: noqa: F401\n"
            "# mypy: ignore-errors\n"
        )
        self.assertEqual(_count_escape_hatches(src), 2)

    def test_verify_json_summary_writes_on_failure(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "summary.json"
            verify_script._write_json_summary(
                str(out_path),
                ok=False,
                started_clean=True,
                stamp_written=None,
                total_sec=1.23,
                steps=[{"name": "guards", "returncode": 1, "elapsed_sec": 0.5}],
            )
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertFalse(data["ok"])
            self.assertIsNone(data["stamp_written"])
            self.assertEqual(data["steps"][0]["returncode"], 1)

    def test_git_dir_env_does_not_pollute_host_repo_config(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host"
            host.mkdir()
            _git(host, "init", "-b", "main")
            host_cfg_path = host / ".git" / "config"
            before_cfg = host_cfg_path.read_text(encoding="utf-8")

            polluted_env = {
                **os.environ,
                "GIT_DIR": str(host / ".git"),
                "GIT_WORK_TREE": str(host),
                "GIT_INDEX_FILE": str(host / ".git" / "index"),
            }
            with mock.patch.dict(os.environ, polluted_env, clear=True):
                self.test_verify_stamp_only_writes_on_clean_matching_tree()
                self.test_install_hooks_and_hook_shell_syntax()

            after_cfg = host_cfg_path.read_text(encoding="utf-8")
            self.assertEqual(after_cfg, before_cfg)
            self.assertNotIn("bare = true", after_cfg)
            self.assertNotIn("[user]", after_cfg)

    def test_hooks_and_gate_scripts_ignore_external_pythonpath(self) -> None:
        from unittest import mock

        for hook_name in ("pre-commit", "pre-push"):
            hook_text = (SCRIPTS_DIR / "git-hooks" / hook_name).read_text(encoding="utf-8")
            self.assertIn(
                "-u PYTHONPATH",
                hook_text,
                f"{hook_name} must unset PYTHONPATH before invoking python3",
            )

        with tempfile.TemporaryDirectory() as tmp:
            shadow_root = Path(tmp) / "shadow_repo"
            (shadow_root / "tests").mkdir(parents=True)
            (shadow_root / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (shadow_root / "tests" / "test_cli_e2e.py").write_text(
                "# Shadow module without TestCLIEndToEnd\n",
                encoding="utf-8",
            )

            polluted_env = {**_clean_git_env(), "PYTHONPATH": str(shadow_root)}
            probe_cmd = [
                sys.executable,
                "-c",
                (
                    "import os, sys, tests.test_cli_e2e as m; "
                    "sys.exit(0 if 'PYTHONPATH' not in os.environ and hasattr(m, 'TestCLIEndToEnd') else 1)"
                ),
            ]
            with mock.patch.dict(os.environ, polluted_env, clear=True):
                rc_check = check_script._run_step("check-no-pythonpath", probe_cmd)
                rc_verify, _ = verify_script._run_step("verify-no-pythonpath", probe_cmd)
            self.assertEqual(rc_check, 0, "check._run_step leaked external PYTHONPATH to child process")
            self.assertEqual(rc_verify, 0, "verify._run_step leaked external PYTHONPATH to child process")


if __name__ == "__main__":
    unittest.main()
