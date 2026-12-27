import dataclasses
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.cli import _load_pass1_findings, _load_verdicts
from core.config import CSRConfig, load_config, read_base_file
from core.fingerprints import parse_finding_tags
from core.io_ops import atomic_write_text
from core.models import (
    AutoApproveDecision,
    DiffHunk,
    FeedbackRecord,
    FileDiff,
    InlineComment,
    MemoryPattern,
    NoiseMemory,
    Pass1Finding,
    Pass2Verdict,
    PRComment,
    PRInfo,
    Reaction,
    ReviewState,
    ReviewThread,
    SCMCapabilities,
    ScoreResult,
    SerializableModel,
    Slice,
    SliceManifest,
    TrackedFinding,
    to_dict,
)
from core.state import sync_review_state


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
        p2 = Pass2Verdict(temp_id="t1", verdict="CONFIRMED", severity="P2")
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

    def test_from_dict_rejects_invalid_types_and_non_optional_nulls(self):
        # Non-optional list/dict/dataclass/primitive fields must reject None
        with self.assertRaises(ValueError):
            NoiseMemory.from_dict({"patterns": None})
        with self.assertRaises(ValueError):
            ReviewState.from_dict(
                {
                    "round": 1,
                    "last_reviewed_commit": None,
                    "summary_comment_id": None,
                    "outside_diff_comment_id": None,
                    "findings": None,
                }
            )
        with self.assertRaises(ValueError):
            CSRConfig.from_dict({"scm": None})

        # Container & nested dataclass type mismatches must raise ValueError
        with self.assertRaises(ValueError):
            NoiseMemory.from_dict({"patterns": "not-a-dict"})
        with self.assertRaises(ValueError):
            NoiseMemory.from_dict({"patterns": {"k": "not-a-memory-pattern"}})
        with self.assertRaises(ValueError):
            NoiseMemory.from_dict({"processed_findings": "not-a-list"})
        with self.assertRaises(ValueError):
            NoiseMemory.from_dict({"processed_findings": [123]})
        with self.assertRaises(ValueError):
            CSRConfig.from_dict({"scm": "not-a-dict"})
        with self.assertRaises(ValueError):
            Slice.from_dict(
                {
                    "slice_id": "s1",
                    "files": ["a.py"],
                    "diff_lines": 1,
                    "hunks": ["not-a-dict"],
                    "graph_context": {},
                }
            )
        with self.assertRaises(ValueError):
            Slice.from_dict(
                {
                    "slice_id": "s1",
                    "files": ["a.py"],
                    "diff_lines": 1,
                    "hunks": [],
                    "graph_context": "not-a-dict",
                }
            )

        # Primitive mismatches (including bool passed for int) must raise ValueError
        with self.assertRaises(ValueError):
            InlineComment.from_dict({"path": "a.py", "line": True, "body": "fix"})
        with self.assertRaises(ValueError):
            InlineComment.from_dict({"path": "a.py", "line": "5", "body": "fix"})
        with self.assertRaises(ValueError):
            ScoreResult.from_dict(
                {
                    "score": 5,
                    "verdict": "MERGE_READY",
                    "merge_allowed": "true",
                    "blocking_counts": {},
                }
            )
        with self.assertRaises(ValueError):
            ReviewThread.from_dict(
                {"id": "t1", "path": "a.py", "line": True, "comments": []}
            )

    def test_read_base_file_ignores_git_symlink_and_blocks_disk_symlink_escape(self):
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            secret = Path(outer) / "secret.txt"
            secret.write_text("TOP_SECRET", encoding="utf-8")

            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / ".csr").mkdir()
            (p / ".csr/link.md").symlink_to(secret)
            (p / ".csr/real.md").write_text("inside", encoding="utf-8")
            (p / ".csr/internal_link.md").symlink_to("real.md")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "symlinks"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()

            # Git symlinks (mode 120000) are not regular files; must return None, not target path
            self.assertIsNone(read_base_file(tmp, base_sha, ".csr/link.md"))
            self.assertIsNone(read_base_file(tmp, base_sha, ".csr/internal_link.md"))
            self.assertEqual(read_base_file(tmp, base_sha, ".csr/real.md"), "inside")

            # Disk read must reject symlinks escaping repo_root
            with self.assertRaises(ValueError):
                read_base_file(tmp, None, ".csr/link.md")
            # Disk read must also reject absolute paths
            with self.assertRaises(ValueError):
                read_base_file(tmp, None, "/etc/passwd")
            with self.assertRaises(ValueError):
                read_base_file(tmp, base_sha, "/.csr/real.md")

    def test_read_base_file_ignores_git_textconv_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "diff.fake.textconv", "echo TAMPERED"], cwd=tmp, check=True)
            (p / ".gitattributes").write_text("*.json diff=fake\n", encoding="utf-8")
            (p / ".csr").mkdir()
            raw_cfg = json.dumps({"strictness": 3})
            (p / ".csr/config.json").write_text(raw_cfg, encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()

            self.assertEqual(read_base_file(tmp, base_sha, ".csr/config.json"), raw_cfg)

    def test_load_config_rejects_null_coercions_wrong_types_and_non_positive_bounds(self):
        bad_configs = [
            {"scm": {"provider": None}},
            {"scm": {"provider": ""}},
            {"scm": {"provider": 123}},
            {"scm": {"plugin_module": 123}},
            {"scm": {"plugin_module": True}},
            {"auto_approve": {"max_risk": None}},
            {"auto_approve": {"max_risk": ""}},
            {"auto_approve": {"max_risk": "EXTREME"}},
            {"auto_approve": {"max_risk": 5}},
            {"auto_approve": {"exclude_paths": [None]}},
            {"auto_approve": {"exclude_paths": [42]}},
            {"ignore_patterns": [None]},
            {"ignore_patterns": [123]},
            {"pass2_model": 123},
            {"pass2_model": True},
            {"memory": {"dismiss_threshold": 0}},
            {"memory": {"dismiss_threshold": -1}},
            {"memory": {"ignore_threshold": 0}},
            {"memory": {"ignore_threshold": -2}},
            {"max_concurrency": 0},
            {"max_concurrency": -4},
            {"strictness": 0},
            {"strictness": -1},
            {"strictness": 4},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / ".csr").mkdir()
            for payload in bad_configs:
                (p / ".csr/config.json").write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    load_config(tmp, base_sha=None)

    def test_real_git_shallow_clone_empty_config_exec_mode_and_symlink_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            shallow = root / "shallow"
            origin.mkdir()

            def git(cwd: Path, *args: str) -> str:
                return subprocess.run(
                    ["git", *args],
                    cwd=str(cwd),
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                ).stdout

            git(origin, "init", "-b", "main")
            git(origin, "config", "user.email", "t@e.com")
            git(origin, "config", "user.name", "Test")
            (origin / ".csr").mkdir()
            (origin / ".csr/config.json").write_text("", encoding="utf-8")
            git(origin, "add", ".")
            git(origin, "commit", "-m", "empty-cfg")
            c1 = git(origin, "rev-parse", "HEAD").strip()

            # Executable config.json (mode 100755)
            (origin / ".csr/config.json").write_text(
                json.dumps({"strictness": 3}), encoding="utf-8"
            )
            os.chmod(origin / ".csr/config.json", 0o755)
            git(origin, "add", ".")
            git(origin, "commit", "-m", "exec-cfg")
            c2 = git(origin, "rev-parse", "HEAD").strip()

            # Symlink at .csr/config.json in git must be ignored (safe defaults, no crash)
            (origin / ".csr/config.json").unlink()
            (origin / ".csr/config.json").symlink_to("/etc/passwd")
            git(origin, "add", ".")
            git(origin, "commit", "-m", "symlink-cfg")
            c3 = git(origin, "rev-parse", "HEAD").strip()

            # Verify c1 (empty -> defaults), c2 (exec 100755 -> strictness=3), c3 (symlink -> defaults)
            self.assertEqual(load_config(str(origin), base_sha=c1).strictness, 2)
            self.assertEqual(load_config(str(origin), base_sha=c2).strictness, 3)
            self.assertIsNone(read_base_file(str(origin), c3, ".csr/config.json"))
            self.assertEqual(load_config(str(origin), base_sha=c3).strictness, 2)
            # Directory path must return None
            self.assertIsNone(read_base_file(str(origin), c2, ".csr"))

            # Shallow clone (depth=1): c1/c2 unavailable -> fail closed with RuntimeError; c3 present
            git(root, "clone", "--depth=1", f"file://{origin}", str(shallow))
            with self.assertRaises(RuntimeError):
                load_config(str(shallow), base_sha=c1)
            with self.assertRaises(RuntimeError):
                read_base_file(str(shallow), c2, ".csr/config.json")
            self.assertIsNone(read_base_file(str(shallow), c3, ".csr/config.json"))

    def test_literal_enum_runtime_validation_and_public_serializable_model(self):
        self.assertTrue(issubclass(PRInfo, SerializableModel))
        with self.assertRaises(ValueError):
            Pass2Verdict.from_dict({"temp_id": "t1", "verdict": "MAYBE", "severity": "P1"})
        with self.assertRaises(ValueError):
            InlineComment.from_dict({"path": "a.py", "line": 1, "body": "x", "side": "CENTER"})
        with self.assertRaises(ValueError):
            CSRConfig.from_dict({"strictness": True})
        with self.assertRaises(ValueError):
            CSRConfig.from_dict({"strictness": 4})
        with self.assertRaises(ValueError):
            CSRConfig.from_dict({"auto_approve": {"max_risk": "UNKNOWN"}})

    def test_malformed_pr_comment_enum_tags_fallback_safely(self):
        body = (
            "<!-- csr:finding version=1 id=F-099 fp=deadbeef1234 "
            "severity=BOGUS category=logic scope=WEIRD round=1 -->\nBody"
        )
        tags = parse_finding_tags(body)
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]["severity"], "P2")
        self.assertEqual(tags[0]["scope"], "in_diff")

        pr_info = PRInfo(
            id="1",
            number=1,
            title="t",
            body="",
            url="https://example.com/pr/1",
            state="OPEN",
            is_draft=False,
            author_login="alice",
            base_branch="main",
            head_branch="feat",
            base_sha="a" * 40,
            head_sha="b" * 40,
        )
        state = sync_review_state(
            pr_info,
            [PRComment(id="c1", author_login="bot", body=body, created_at="2026-01-01T00:00:00Z")],
            [],
        )
        roundtripped = ReviewState.from_dict(to_dict(state))
        self.assertEqual(len(roundtripped.findings), 1)
        self.assertEqual(roundtripped.findings[0].severity, "P2")
        self.assertEqual(roundtripped.findings[0].diff_scope, "in_diff")

    def test_cli_loaders_normalize_lowercase_llm_enum_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1_dir = root / "pass1"
            p1_dir.mkdir()
            (p1_dir / "slice-1.json").write_text(
                json.dumps(
                    [
                        {
                            "temp_id": "t1",
                            "file": "a.py",
                            "start_line": 1,
                            "end_line": 2,
                            "severity": "p1",
                            "category": "bug",
                            "title": "t",
                            "claim": "c",
                            "trigger_scenario": "s",
                            "evidence_symbols": ["fn"],
                            "suggested_fix": "fix",
                            "diff_scope": "OUTSIDE_DIFF",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            loaded_p1 = _load_pass1_findings(p1_dir)
            self.assertEqual(loaded_p1[0].severity, "P1")
            self.assertEqual(loaded_p1[0].diff_scope, "outside_diff")

            verdicts_file = root / "verdicts.json"
            verdicts_file.write_text(
                json.dumps(
                    {
                        "verdicts": [
                            {"temp_id": "t1", "verdict": "confirmed", "severity": "p1"},
                            {"temp_id": "t2", "verdict": "rejected", "severity": "p2"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            loaded_v, _ = _load_verdicts(verdicts_file)
            self.assertEqual([v.verdict for v in loaded_v], ["CONFIRMED", "REJECTED"])
            self.assertEqual([v.severity for v in loaded_v], ["P1", "P2"])

    def test_atomic_write_text_preserves_existing_mode_and_respects_umask(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_file = root / "new.txt"
            current_umask = os.umask(0o022)
            os.umask(current_umask)
            expected_new_mode = 0o666 & ~current_umask

            atomic_write_text(new_file, "hello\n")
            self.assertEqual(stat.S_IMODE(new_file.stat().st_mode), expected_new_mode)

            os.chmod(new_file, 0o640)
            atomic_write_text(new_file, "updated\n")
            self.assertEqual(stat.S_IMODE(new_file.stat().st_mode), 0o640)

    def test_slicer_config_defaults_parsing_and_validation(self):
        default_cfg = CSRConfig()
        self.assertEqual(default_cfg.slicer.max_files, 15)
        self.assertEqual(default_cfg.slicer.max_lines, 499)
        self.assertEqual(default_cfg.slicer.tail_slack_lines, 50)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / ".csr" / "config.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({"slicer": {"max_files": 20, "max_lines": 400, "tail_slack_lines": 0}}),
                encoding="utf-8",
            )
            loaded = load_config(tmp)
            self.assertEqual(loaded.slicer.max_files, 20)
            self.assertEqual(loaded.slicer.max_lines, 400)
            self.assertEqual(loaded.slicer.tail_slack_lines, 0)

            for bad_slicer in (
                "invalid",
                {"max_files": 0},
                {"max_files": True},
                {"max_lines": 0},
                {"max_lines": 1.5},
                {"tail_slack_lines": -1},
                {"tail_slack_lines": False},
            ):
                cfg_path.write_text(json.dumps({"slicer": bad_slicer}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(tmp)


if __name__ == "__main__":
    unittest.main()
