import dataclasses
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.config import CSRConfig, load_config, read_base_file
from core.models import (
    AutoApproveDecision,
    DiffHunk,
    FeedbackRecord,
    FileDiff,
    InlineComment,
    MemoryPattern,
    NoiseMemory,
    PRComment,
    PRInfo,
    Pass1Finding,
    Pass2Verdict,
    Reaction,
    ReviewState,
    ReviewThread,
    SCMCapabilities,
    ScoreResult,
    Slice,
    SliceManifest,
    TrackedFinding,
    to_dict,
)


class TestModelsAndConfig(unittest.TestCase):
    def test_pr_info_roundtrip(self):
        pr = PRInfo(
            id="42",
            number=42,
            title="Fix auth",
            body="",
            url="https://example/42",
            state="OPEN",
            is_draft=False,
            author_login="alice",
            base_branch="main",
            head_branch="feat/auth",
            base_sha="aaa111",
            head_sha="bbb222",
            merge_commit_sha=None,
            merged_at=None,
        )
        raw = to_dict(pr)
        self.assertEqual(PRInfo.from_dict(raw), pr)

    def test_nested_models_roundtrip(self):
        thread = ReviewThread(
            id="t1",
            path="src/app.py",
            line=10,
            start_line=8,
            is_resolved=False,
            is_outdated=False,
            comments=[
                PRComment(
                    id="c1",
                    author_login="bob",
                    body="looks risky",
                    created_at="2026-12-24T00:00:00Z",
                    reactions=[Reaction(content="THUMBS_UP", user_login="alice")],
                )
            ],
        )
        self.assertEqual(ReviewThread.from_dict(to_dict(thread)), thread)

        manifest = SliceManifest(
            slices=[
                Slice(
                    slice_id="s1",
                    files=["src/app.py"],
                    diff_lines=12,
                    hunks=[{"file": "src/app.py", "header": "@@ -1,2 +1,3 @@"}],
                    graph_context={"callers": ["main"]},
                    oversized_hunk=False,
                )
            ],
            ignored_files=["package-lock.json"],
            binary_files=["logo.png"],
            total_diff_lines=12,
            warnings=[],
        )
        self.assertEqual(SliceManifest.from_dict(to_dict(manifest)), manifest)

        state = ReviewState(
            round=2,
            last_reviewed_commit="deadbeef",
            summary_comment_id="sum-1",
            outside_diff_comment_id=None,
            findings=[
                TrackedFinding(
                    id="F-1",
                    fp="fp-123",
                    file="src/app.py",
                    start_line=10,
                    end_line=12,
                    severity="P1",
                    category="correctness",
                    title="Null check missing",
                    claim="user may be None",
                    diff_scope="in_diff",
                    status="open",
                    round_introduced=1,
                    suggested_fix="if user is None: return",
                    suggested_fix_code="if user is None:\n    return",
                    comment_url="https://example/c/1",
                    dismissal_reason=None,
                )
            ],
        )
        self.assertEqual(ReviewState.from_dict(to_dict(state)), state)

        memory = NoiseMemory(
            patterns={
                "style:*.py:unused-import": MemoryPattern(
                    pattern_key="style:*.py:unused-import",
                    category="style",
                    path_glob="*.py",
                    pattern_slug="unused-import",
                    summary="Unused import nit",
                    status="suppressed",
                    shown=4,
                    adopted=0,
                    dismissed=3,
                    ignored=1,
                    thumbs_up=0,
                    thumbs_down=1,
                    sample_prs=["12"],
                    rationales=["handled by ruff"],
                )
            },
            processed_findings=["12:F-1"],
            false_positive_calibration=[{"fp": "fp-1", "note": "guard upstream"}],
        )
        self.assertEqual(NoiseMemory.from_dict(to_dict(memory)), memory)

        # Verify remaining models instantiate and roundtrip cleanly
        caps = SCMCapabilities()
        self.assertEqual(SCMCapabilities.from_dict(to_dict(caps)), caps)
        inline = InlineComment(path="a.py", line=5, body="fix")
        self.assertEqual(InlineComment.from_dict(to_dict(inline)), inline)
        fdiff = FileDiff(
            path="a.py",
            old_path=None,
            is_binary=False,
            is_rename=False,
            hunks=[DiffHunk(old_start=1, old_count=1, new_start=1, new_count=2, header="@@ -1 +1,2 @@", lines=["+x"], diff_lines=1)],
            diff_lines=1,
        )
        self.assertEqual(FileDiff.from_dict(to_dict(fdiff)), fdiff)
        p1 = Pass1Finding(
            temp_id="t1",
            slice_id="s1",
            file="a.py",
            start_line=1,
            end_line=2,
            severity="P2",
            category="style",
            title="t",
            claim="c",
            trigger_scenario="s",
            evidence_symbols=["fn"],
            suggested_fix="fix",
        )
        self.assertEqual(Pass1Finding.from_dict(to_dict(p1)), p1)
        p2 = Pass2Verdict(temp_id="t1", verdict="confirmed", severity="P2")
        self.assertEqual(Pass2Verdict.from_dict(to_dict(p2)), p2)
        sr = ScoreResult(score=5, verdict="MERGE_READY", merge_allowed=True, blocking_counts={"P0": 0, "P1": 0, "P2": 0})
        self.assertEqual(ScoreResult.from_dict(to_dict(sr)), sr)
        aad = AutoApproveDecision(should_approve=True, reasons=[])
        self.assertEqual(AutoApproveDecision.from_dict(to_dict(aad)), aad)
        fb = FeedbackRecord(
            pr_id="1",
            finding_id="F-1",
            fp="fp1",
            severity="P2",
            category="style",
            path_glob="*.py",
            pattern_slug="slug",
            summary="sum",
            outcome="ADOPTED",
        )
        self.assertEqual(FeedbackRecord.from_dict(to_dict(fb)), fb)

    def test_missing_config_uses_safe_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(tmp, base_sha=None)
            self.assertIsInstance(cfg, CSRConfig)
            self.assertEqual(cfg.scm.provider, "github")
            self.assertIsNone(cfg.scm.plugin_module)
            self.assertEqual(cfg.scm.options, {})
            self.assertTrue(cfg.auto_approve.enabled)
            self.assertEqual(cfg.auto_approve.max_risk, "CRITICAL")
            self.assertEqual(cfg.auto_approve.exclude_paths, [])
            self.assertEqual(cfg.memory.dismiss_threshold, 3)
            self.assertEqual(cfg.memory.ignore_threshold, 5)
            self.assertEqual(cfg.strictness, 2)
            self.assertIsNone(cfg.pass2_model)
            self.assertEqual(cfg.max_concurrency, 4)
            self.assertIn("package-lock.json", cfg.ignore_patterns)

    def test_base_branch_config_ignores_pr_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text(
                json.dumps(
                    {
                        "auto_approve": {
                            "enabled": False,
                            "max_risk": "LOW",
                            "exclude_paths": ["src/auth/**"],
                        }
                    }
                )
            )
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()
            # PR branch tampers with .csr/config.json
            (p / ".csr/config.json").write_text(
                json.dumps(
                    {
                        "auto_approve": {
                            "enabled": True,
                            "max_risk": "CRITICAL",
                            "exclude_paths": [],
                        }
                    }
                )
            )
            subprocess.run(["git", "commit", "-am", "tamper"], cwd=tmp, check=True, capture_output=True)
            cfg = load_config(tmp, base_sha=base_sha)
            self.assertFalse(cfg.auto_approve.enabled)
            self.assertEqual(cfg.auto_approve.max_risk, "LOW")
            self.assertEqual(cfg.auto_approve.exclude_paths, ["src/auth/**"])

    def test_base_sha_does_not_fallback_to_working_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / "README.md").write_text("init\n")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()

            # PR adds .csr/config.json that did NOT exist on base_sha
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text(json.dumps({"auto_approve": {"enabled": False}}))
            self.assertIsNone(read_base_file(tmp, base_sha, ".csr/config.json"))
            cfg = load_config(tmp, base_sha=base_sha)
            self.assertTrue(cfg.auto_approve.enabled)

    def test_malformed_json_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text("{not valid json")
            with self.assertRaises(ValueError):
                load_config(tmp, base_sha=None)

    def test_invalid_config_types_and_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text(json.dumps({"auto_approve": {"enabled": "false"}}))
            with self.assertRaises(ValueError):
                load_config(tmp, base_sha=None)

            (p / ".csr/config.json").write_text(json.dumps({"strictness": True}))
            with self.assertRaises(ValueError):
                load_config(tmp, base_sha=None)

            with self.assertRaises(ValueError):
                read_base_file(tmp, None, "../etc/passwd")

    def test_csr_config_roundtrip(self):
        cfg = CSRConfig()
        self.assertEqual(CSRConfig.from_dict(to_dict(cfg)), cfg)

    def test_scm_capabilities_is_frozen(self):
        caps = SCMCapabilities()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            caps.supports_approve = False  # type: ignore[misc]

    def test_read_base_file_rejects_invalid_base_sha_and_git_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Non-git directory with base_sha must fail closed, not return None
            with self.assertRaises(RuntimeError):
                read_base_file(tmp, "a" * 40, ".csr/config.json")

            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text(json.dumps({"auto_approve": {"enabled": False}}))
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            # Even with staged file in index, empty/whitespace base_sha must be rejected
            for bad_sha in ("", "   ", "-p", "--help", "abc\ndef"):
                with self.assertRaises(ValueError):
                    read_base_file(tmp, bad_sha, ".csr/config.json")

            subprocess.run(["git", "commit", "-m", "base"], cwd=tmp, check=True, capture_output=True)
            with self.assertRaises(RuntimeError):
                read_base_file(tmp, "0" * 40, ".csr/config.json")

    def test_read_base_file_utf8_under_c_locale(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / ".csr").mkdir()
            utf8_rules = "# Rules\n不要忽略空指针 — café\n"
            (p / ".csr/rules.md").write_text(utf8_rules, encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "utf8"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()

            with mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C"}):
                content = read_base_file(tmp, base_sha, ".csr/rules.md")
            self.assertEqual(content, utf8_rules)


if __name__ == "__main__":
    unittest.main()
