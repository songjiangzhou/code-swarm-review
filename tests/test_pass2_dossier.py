"""Unit and CLI integration tests for Pass 2 Dossier pre-packing and zero-candidate short-circuit."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "core.cli", *args],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )


def _make_preflight(
    tmp_path: Path,
    checkout_path: Path,
    *,
    mode: str = "FULL",
    strictness: int = 2,
    prior_findings: list[dict[str, Any]] | None = None,
    base_suppressed_rules_md: str = "- suppress demo noise",
    base_noise_memory: dict[str, Any] | None = None,
) -> Path:
    diff_path = tmp_path / "full.diff"
    diff_path.write_text(
        "diff --git a/src/app.py b/src/app.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,3 +1,4 @@\n"
        " def calc(x):\n"
        "-    return x\n"
        "+    if x == 0:\n"
        "+        return 1 / x\n"
        "     return x + 1\n",
        encoding="utf-8",
    )
    preflight_path = tmp_path / "preflight.json"
    payload = {
        "pr_key": "42",
        "round": 1 if not prior_findings else 2,
        "mode": mode,
        "incremental_source": "full" if mode == "FULL" else "range",
        "pr_info": {
            "id": "42",
            "number": 42,
            "title": "Test PR",
            "body": "",
            "author_login": "alice",
            "base_branch": "main",
            "head_branch": "feat/test",
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "state": "OPEN",
            "is_draft": False,
            "url": "https://example.com/pr/42",
        },
        "checkout": {
            "repo_root": str(checkout_path),
            "checkout_path": str(checkout_path),
            "is_temporary": False,
            "graph_project_name": "demo-repo",
            "keep_worktree": False,
            "temp_ref": None,
        },
        "config": {
            "strictness": strictness,
        },
        "capabilities": {
            "supports_inline_comments": True,
            "supports_comment_edit": True,
            "supports_approve": True,
            "supports_thread_resolution": True,
        },
        "prior_state": {
            "round": 0 if not prior_findings else 1,
            "last_reviewed_commit": None if not prior_findings else "c" * 40,
            "summary_comment_id": None,
            "outside_diff_comment_id": None,
            "findings": prior_findings or [],
        },
        "diff_path": str(diff_path),
        "full_diff_path": str(diff_path),
        "base_rules_md": "# Rules\n",
        "base_positive_rules_md": "# Positive\n",
        "base_suppressed_rules_md": base_suppressed_rules_md,
        "constitution_sources": [],
        "base_noise_memory": base_noise_memory or {"version": 1, "patterns": []},
        "warnings": [],
    }
    preflight_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return preflight_path


def _write_pass1_file(pass1_dir: Path, slice_id: str, findings: list[dict[str, Any]]) -> None:
    pass1_dir.mkdir(parents=True, exist_ok=True)
    (pass1_dir / f"{slice_id}.json").write_text(
        json.dumps({"slice_id": slice_id, "findings": findings}, indent=2),
        encoding="utf-8",
    )


class TestSourceWindowReaderL1(unittest.TestCase):
    def test_reads_bounded_window_and_truncates_long_lines(self) -> None:
        from core.io_ops import read_source_window

        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            target = checkout / "src" / "app.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            lines = [f"line_{i:02d}" for i in range(1, 21)]
            lines[9] = "x" * 400  # line 10 is overly long
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")

            win = read_source_window(
                checkout, "src/app.py", 10, 11, context_lines=2, max_line_chars=50
            )
            self.assertEqual(win["status"], "ok")
            self.assertEqual(win["window_start"], 8)
            self.assertEqual(win["window_end"], 13)
            self.assertEqual(win["target_start"], 10)
            self.assertEqual(win["target_end"], 11)
            self.assertEqual(win["total_lines"], 20)
            self.assertEqual(len(win["lines"]), 6)
            self.assertEqual(win["truncated_lines"], 1)
            self.assertTrue(win["lines"][2].endswith("...[truncated]"))
            self.assertLessEqual(len(win["lines"][2]), 50 + len(" ...[truncated]"))

    def test_guards_path_traversal_symlink_missing_binary_and_large_files(self) -> None:
        from core.io_ops import read_source_window

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "secret.txt"
            outside.write_text("top-secret\n", encoding="utf-8")

            checkout = root / "checkout"
            checkout.mkdir()
            escaped_link = checkout / "escape.py"
            escaped_link.symlink_to(outside)

            binary_file = checkout / "bin.dat"
            binary_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00IHDR")

            big_file = checkout / "big.txt"
            big_file.write_text("a" * 2048, encoding="utf-8")

            r_trav = read_source_window(checkout, "../secret.txt", 1, 1)
            self.assertEqual(r_trav["status"], "unavailable")
            self.assertEqual(r_trav["reason"], "path_outside_checkout")

            r_abs = read_source_window(checkout, str(outside), 1, 1)
            self.assertEqual(r_abs["status"], "unavailable")
            self.assertEqual(r_abs["reason"], "path_outside_checkout")

            r_sym = read_source_window(checkout, "escape.py", 1, 1)
            self.assertEqual(r_sym["status"], "unavailable")
            self.assertEqual(r_sym["reason"], "path_outside_checkout")

            r_missing = read_source_window(checkout, "does/not/exist.py", 1, 5)
            self.assertEqual(r_missing["status"], "unavailable")
            self.assertEqual(r_missing["reason"], "file_not_found")

            r_bin = read_source_window(checkout, "bin.dat", 1, 1)
            self.assertEqual(r_bin["status"], "unavailable")
            self.assertEqual(r_bin["reason"], "binary_file")

            r_big = read_source_window(checkout, "big.txt", 1, 1, max_file_bytes=512)
            self.assertEqual(r_big["status"], "unavailable")
            self.assertEqual(r_big["reason"], "file_too_large")

    def test_batch_read_source_windows_deduplicates_coordinates(self) -> None:
        from core.io_ops import read_source_windows

        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            (checkout / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
            result = read_source_windows(
                checkout,
                [("a.py", 2, 2), ("a.py", 2, 2), ("missing.py", 1, 1)],
                context_lines=1,
            )
            self.assertEqual(len(result), 2)
            self.assertEqual(result[("a.py", 2, 2)]["status"], "ok")
            self.assertEqual(result[("missing.py", 1, 1)]["status"], "unavailable")

    def test_splits_only_on_lf_preserving_form_feed_and_handling_crlf(self) -> None:
        from core.io_ops import read_source_window

        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            target = checkout / "ff.py"
            target.write_bytes(b"line1\x0cstill_line1\r\nline2\nline3\r\n")

            win = read_source_window(checkout, "ff.py", 2, 2, context_lines=1)
            self.assertEqual(win["status"], "ok")
            self.assertEqual(win["total_lines"], 3)
            self.assertEqual(win["window_start"], 1)
            self.assertEqual(win["window_end"], 3)
            self.assertEqual(win["target_start"], 2)
            self.assertEqual(win["target_end"], 2)
            self.assertEqual(win["lines"], ["line1\x0cstill_line1", "line2", "line3"])

    def test_out_of_range_lines_return_unavailable_with_original_coordinates(self) -> None:
        from core.io_ops import read_source_window

        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            (checkout / "short.py").write_text("a\nb\nc\n", encoding="utf-8")
            (checkout / "empty.py").write_text("", encoding="utf-8")

            fully_oob = read_source_window(checkout, "short.py", 10, 12, context_lines=2)
            self.assertEqual(fully_oob["status"], "unavailable")
            self.assertEqual(fully_oob["reason"], "line_out_of_range")
            self.assertEqual(fully_oob["file"], "short.py")
            self.assertEqual(fully_oob["target_start"], 10)
            self.assertEqual(fully_oob["target_end"], 12)
            self.assertEqual(fully_oob["total_lines"], 3)

            partial_oob = read_source_window(checkout, "short.py", 2, 5, context_lines=2)
            self.assertEqual(partial_oob["status"], "unavailable")
            self.assertEqual(partial_oob["reason"], "line_out_of_range")
            self.assertEqual(partial_oob["target_start"], 2)
            self.assertEqual(partial_oob["target_end"], 5)
            self.assertEqual(partial_oob["total_lines"], 3)

            empty_oob = read_source_window(checkout, "empty.py", 1, 1, context_lines=2)
            self.assertEqual(empty_oob["status"], "unavailable")
            self.assertEqual(empty_oob["reason"], "line_out_of_range")
            self.assertEqual(empty_oob["target_start"], 1)
            self.assertEqual(empty_oob["target_end"], 1)
            self.assertEqual(empty_oob["total_lines"], 0)


class TestPass2DossierPureL2(unittest.TestCase):
    def test_format_code_snippet_highlights_target_lines(self) -> None:
        from core.pass2_dossier import format_code_snippet

        snippet = format_code_snippet(
            {
                "status": "ok",
                "file": "src/app.py",
                "window_start": 9,
                "window_end": 11,
                "target_start": 10,
                "target_end": 10,
                "total_lines": 50,
                "lines": ["def f(x):", "    return 1 / x", ""],
                "truncated_lines": 0,
            }
        )
        self.assertEqual(snippet["status"], "ok")
        self.assertEqual(
            snippet["text"],
            "   9 | def f(x):\n> 10 |     return 1 / x\n  11 | ",
        )

    def test_format_code_snippet_preserves_coordinates_for_out_of_range_unavailable(self) -> None:
        from core.pass2_dossier import format_code_snippet

        snippet = format_code_snippet(
            {
                "status": "unavailable",
                "reason": "line_out_of_range",
                "file": "src/short.py",
                "target_start": 40,
                "target_end": 45,
                "total_lines": 12,
            }
        )
        self.assertEqual(snippet["status"], "unavailable")
        self.assertEqual(snippet["reason"], "line_out_of_range")
        self.assertEqual(snippet["file"], "src/short.py")
        self.assertEqual(snippet["target_start"], 40)
        self.assertEqual(snippet["target_end"], 45)
        self.assertEqual(snippet["total_lines"], 12)
        self.assertEqual(snippet["text"], "")

    def test_build_pass2_dossier_skip_semantics_and_strictness3_no_p2_pruning(self) -> None:
        from core.models import Pass1Finding
        from core.pass2_dossier import (
            build_empty_verdicts_payload,
            build_pass2_dossier,
            extract_open_prior_findings,
        )
        from core.pass2_ops import cluster_pass1_findings

        base_preflight: dict[str, Any] = {
            "mode": "INCREMENTAL",
            "config": {"strictness": 3},
            "prior_state": {
                "findings": [
                    {
                        "id": "F-001",
                        "fp": "abcdef123456",
                        "file": "src/app.py",
                        "start_line": 2,
                        "end_line": 2,
                        "severity": "P1",
                        "category": "bug",
                        "title": "Closed item",
                        "claim": "Fixed",
                        "diff_scope": "in_diff",
                        "status": "addressed",
                        "round_introduced": 1,
                        "related_locations": [],
                    }
                ]
            },
            "base_suppressed_rules_md": "suppressed",
            "base_noise_memory": {"version": 1, "patterns": []},
            "checkout": {"checkout_path": "/tmp/demo", "graph_project_name": "demo"},
        }

        # Case 1: 0 clusters and 0 open prior findings -> can_skip_pass2 = True
        empty_clustered = cluster_pass1_findings([])
        self.assertEqual(extract_open_prior_findings(base_preflight), [])
        dossier_empty = build_pass2_dossier(empty_clustered, base_preflight, {})
        self.assertTrue(dossier_empty["can_skip_pass2"])
        self.assertEqual(build_empty_verdicts_payload(), {"verdicts": [], "prior_updates": {}})

        # Case 2: strictness=3 with P2 candidate -> MUST NOT skip (Pass 2 may upgrade P2 -> P1/P0)
        p2_finding = Pass1Finding(
            temp_id="S01-01",
            slice_id="slice-01",
            file="src/app.py",
            start_line=3,
            end_line=3,
            severity="P2",
            category="logic",
            title="Potential edge bug",
            claim="May divide by zero",
            trigger_scenario="Call calc(0)",
            evidence_symbols=["calc"],
            suggested_fix="Guard against zero",
            diff_scope="in_diff",
        )
        clustered_p2 = cluster_pass1_findings([p2_finding])
        dossier_p2 = build_pass2_dossier(clustered_p2, base_preflight, {})
        self.assertFalse(dossier_p2["can_skip_pass2"])

        # Case 3: 0 clusters but open prior finding -> MUST NOT skip
        preflight_with_open = json.loads(json.dumps(base_preflight))
        preflight_with_open["prior_state"]["findings"][0]["status"] = "author_disputed_p0"
        dossier_open = build_pass2_dossier(empty_clustered, preflight_with_open, {})
        self.assertFalse(dossier_open["can_skip_pass2"])
        self.assertEqual(len(dossier_open["review_context"]["open_prior_findings"]), 1)


class TestPreparePass2CLI(unittest.TestCase):
    def test_without_preflight_preserves_legacy_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pass1_dir = root / "pass1"
            _write_pass1_file(
                pass1_dir,
                "slice-01",
                [
                    {
                        "temp_id": "S01-01",
                        "file": "src/app.py",
                        "start_line": 3,
                        "end_line": 3,
                        "severity": "P1",
                        "category": "bug",
                        "title": "Zero division",
                        "claim": "x == 0 divides by zero",
                        "trigger_scenario": "calc(0)",
                        "evidence_symbols": ["calc"],
                        "suggested_fix": "Return 0 when x == 0",
                        "diff_scope": "in_diff",
                    }
                ],
            )
            out_path = root / "clustered.json"
            proc = _run_cli("prepare-pass2", "--pass1-dir", str(pass1_dir), "--out", str(out_path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stdout_data = json.loads(proc.stdout)
            self.assertEqual(
                set(stdout_data.keys()),
                {"out_path", "raw_count", "cluster_count", "deduped_count"},
            )
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertNotIn("review_context", written)
            self.assertNotIn("can_skip_pass2", written)
            self.assertNotIn("code_snippet", written["clusters"][0])

    def test_verdicts_out_without_preflight_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pass1_dir = root / "pass1"
            pass1_dir.mkdir()
            proc = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(root / "clustered.json"),
                "--verdicts-out",
                str(root / "verdicts.json"),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--preflight", proc.stderr)

    def test_preflight_dossier_packs_snippets_for_clusters_and_open_priors_with_related_locations(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            (checkout / "src").mkdir(parents=True)
            (checkout / "src" / "app.py").write_text(
                "def calc(x):\n    if x == 0:\n        return 1 / x\n    return x + 1\n",
                encoding="utf-8",
            )
            (checkout / "src" / "helper.py").write_text(
                "def helper(y):\n    return 10 / y\n",
                encoding="utf-8",
            )
            preflight_path = _make_preflight(
                root,
                checkout,
                mode="INCREMENTAL",
                strictness=2,
                prior_findings=[
                    {
                        "id": "F-001",
                        "fp": "111111111111",
                        "file": "src/app.py",
                        "start_line": 2,
                        "end_line": 3,
                        "severity": "P1",
                        "category": "bug",
                        "title": "Prior bug",
                        "claim": "Zero check missing",
                        "diff_scope": "in_diff",
                        "status": "open",
                        "round_introduced": 1,
                        "related_locations": [
                            {"file": "src/helper.py", "start_line": 2, "end_line": 2}
                        ],
                    },
                    {
                        "id": "F-002",
                        "fp": "222222222222",
                        "file": "src/app.py",
                        "start_line": 1,
                        "end_line": 1,
                        "severity": "P2",
                        "category": "style",
                        "title": "Already dismissed",
                        "claim": "Dismissed",
                        "diff_scope": "in_diff",
                        "status": "dismissed",
                        "round_introduced": 1,
                        "related_locations": [],
                    },
                ],
            )
            pass1_dir = root / "pass1"
            _write_pass1_file(
                pass1_dir,
                "slice-01",
                [
                    {
                        "temp_id": "S01-01",
                        "file": "src/app.py",
                        "start_line": 3,
                        "end_line": 3,
                        "severity": "P1",
                        "category": "bug",
                        "title": "Zero division",
                        "claim": "x == 0 divides by zero",
                        "trigger_scenario": "calc(0)",
                        "evidence_symbols": ["calc"],
                        "suggested_fix": "Return 0 when x == 0",
                        "diff_scope": "in_diff",
                    },
                    {
                        "temp_id": "S01-02",
                        "file": "../outside.py",
                        "start_line": 1,
                        "end_line": 1,
                        "severity": "P2",
                        "category": "bug",
                        "title": "Traversal path",
                        "claim": "Escapes checkout",
                        "trigger_scenario": "Read outside checkout",
                        "evidence_symbols": ["outside"],
                        "suggested_fix": "Use relative repo path",
                        "diff_scope": "in_diff",
                    },
                ],
            )

            out_path = root / "clustered.json"
            verdicts_out = root / "verdicts.json"
            proc = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(out_path),
                "--preflight",
                str(preflight_path),
                "--context-lines",
                "2",
                "--verdicts-out",
                str(verdicts_out),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stdout_data = json.loads(proc.stdout)
            self.assertFalse(stdout_data["can_skip_pass2"])
            self.assertFalse(stdout_data["skipped_verdicts_written"])
            self.assertFalse(verdicts_out.exists())

            dossier = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertFalse(dossier["can_skip_pass2"])
            by_tid = {c["canonical_temp_id"]: c for c in dossier["clusters"]}
            self.assertEqual(by_tid["S01-01"]["code_snippet"]["status"], "ok")
            self.assertIn("> 3 |         return 1 / x", by_tid["S01-01"]["code_snippet"]["text"])
            self.assertEqual(by_tid["S01-02"]["code_snippet"]["status"], "unavailable")
            self.assertEqual(by_tid["S01-02"]["code_snippet"]["reason"], "path_outside_checkout")

            ctx = dossier["review_context"]
            self.assertEqual(ctx["mode"], "INCREMENTAL")
            self.assertEqual(ctx["strictness"], 2)
            self.assertEqual(ctx["base_suppressed_rules_md"], "- suppress demo noise")
            self.assertEqual(ctx["checkout"]["checkout_path"], str(checkout))
            self.assertEqual(len(ctx["open_prior_findings"]), 1)
            open_item = ctx["open_prior_findings"][0]
            self.assertEqual(open_item["id"], "F-001")
            self.assertEqual(open_item["code_snippet"]["status"], "ok")
            self.assertEqual(open_item["related_locations"][0]["code_snippet"]["status"], "ok")
            self.assertIn(
                "> 2 |     return 10 / y",
                open_item["related_locations"][0]["code_snippet"]["text"],
            )

    def test_zero_candidate_short_circuit_writes_valid_verdicts_accepted_by_validate_pass2(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            checkout.mkdir()
            preflight_path = _make_preflight(root, checkout, mode="FULL", strictness=2)
            pass1_dir = root / "pass1"
            _write_pass1_file(pass1_dir, "slice-01", [])

            clusters_path = root / "clustered.json"
            verdicts_path = root / "verdicts.json"
            final_path = root / "final.json"

            prep = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(clusters_path),
                "--preflight",
                str(preflight_path),
                "--verdicts-out",
                str(verdicts_path),
            )
            self.assertEqual(prep.returncode, 0, prep.stderr)
            prep_out = json.loads(prep.stdout)
            self.assertTrue(prep_out["can_skip_pass2"])
            self.assertTrue(prep_out["skipped_verdicts_written"])
            self.assertTrue(verdicts_path.is_file())
            self.assertEqual(
                json.loads(verdicts_path.read_text(encoding="utf-8")),
                {"verdicts": [], "prior_updates": {}},
            )

            val = _run_cli(
                "validate-pass2",
                "--preflight",
                str(preflight_path),
                "--pass1-dir",
                str(pass1_dir),
                "--verdicts",
                str(verdicts_path),
                "--clusters",
                str(clusters_path),
                "--risk-level",
                "LOW",
                "--out",
                str(final_path),
            )
            self.assertEqual(val.returncode, 0, val.stderr)
            val_out = json.loads(val.stdout)
            self.assertEqual(val_out["score"], 5)
            self.assertEqual(val_out["new_finding_count"], 0)

    def test_strictness3_with_p2_candidate_does_not_short_circuit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            (checkout / "src").mkdir(parents=True)
            (checkout / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            preflight_path = _make_preflight(root, checkout, mode="FULL", strictness=3)
            pass1_dir = root / "pass1"
            _write_pass1_file(
                pass1_dir,
                "slice-01",
                [
                    {
                        "temp_id": "S01-01",
                        "file": "src/app.py",
                        "start_line": 1,
                        "end_line": 1,
                        "severity": "P2",
                        "category": "logic",
                        "title": "Underestimated bug",
                        "claim": "Might actually be P1",
                        "trigger_scenario": "Call with edge value",
                        "evidence_symbols": ["x"],
                        "suggested_fix": "Validate x",
                        "diff_scope": "in_diff",
                    }
                ],
            )
            verdicts_path = root / "verdicts.json"
            prep = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(root / "clustered.json"),
                "--preflight",
                str(preflight_path),
                "--verdicts-out",
                str(verdicts_path),
            )
            self.assertEqual(prep.returncode, 0, prep.stderr)
            prep_out = json.loads(prep.stdout)
            self.assertFalse(prep_out["can_skip_pass2"])
            self.assertFalse(prep_out["skipped_verdicts_written"])
            self.assertFalse(verdicts_path.exists())

    def test_negative_context_lines_and_open_prior_prevent_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "repo"
            checkout.mkdir()
            pass1_dir = root / "pass1"
            _write_pass1_file(pass1_dir, "slice-01", [])
            preflight_path = _make_preflight(
                root,
                checkout,
                mode="INCREMENTAL",
                strictness=2,
                prior_findings=[
                    {
                        "id": "F-009",
                        "fp": "999999999999",
                        "file": "src/missing.py",
                        "start_line": 10,
                        "end_line": 12,
                        "severity": "P1",
                        "category": "bug",
                        "title": "Still open prior",
                        "claim": "Needs verification",
                        "diff_scope": "in_diff",
                        "status": "still_open",
                        "round_introduced": 1,
                        "related_locations": [],
                    }
                ],
            )
            bad_ctx = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(root / "bad.json"),
                "--preflight",
                str(preflight_path),
                "--context-lines",
                "-1",
            )
            self.assertNotEqual(bad_ctx.returncode, 0)
            self.assertIn("--context-lines", bad_ctx.stderr)

            verdicts_path = root / "verdicts.json"
            prep = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(root / "clustered.json"),
                "--preflight",
                str(preflight_path),
                "--verdicts-out",
                str(verdicts_path),
            )
            self.assertEqual(prep.returncode, 0, prep.stderr)
            prep_out = json.loads(prep.stdout)
            self.assertFalse(prep_out["can_skip_pass2"])
            self.assertFalse(prep_out["skipped_verdicts_written"])
            self.assertEqual(prep_out["open_prior_count"], 1)
            self.assertFalse(verdicts_path.exists())

    def test_prepare_pass2_propagates_review_intent_md_into_review_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout = root / "checkout"
            (checkout / "src").mkdir(parents=True)
            (checkout / "src" / "app.py").write_text("def calc(x):\n    return x\n", encoding="utf-8")
            pass1_dir = root / "pass1"
            _write_pass1_file(pass1_dir, "slice-01", [])
            preflight_path = _make_preflight(root, checkout)
            pf_data = json.loads(preflight_path.read_text(encoding="utf-8"))
            pf_data["review_intent_md"] = "# Intent\nNon-Goals: no refactor"
            preflight_path.write_text(json.dumps(pf_data, indent=2), encoding="utf-8")

            clustered_out = root / "clustered.json"
            prep = _run_cli(
                "prepare-pass2",
                "--pass1-dir",
                str(pass1_dir),
                "--out",
                str(clustered_out),
                "--preflight",
                str(preflight_path),
            )
            self.assertEqual(prep.returncode, 0, prep.stderr)
            dossier = json.loads(clustered_out.read_text(encoding="utf-8"))
            self.assertEqual(
                dossier["review_context"]["review_intent_md"],
                "# Intent\nNon-Goals: no refactor",
            )

    def test_prepare_pass2_populates_round_and_prior_addressed_buckets(self) -> None:
        from core.pass2_dossier import build_pass2_dossier
        from core.pass2_ops import cluster_pass1_findings

        preflight: dict[str, Any] = {
            "round": 3,
            "mode": "INCREMENTAL",
            "config": {"strictness": 2},
            "prior_state": {
                "round": 2,
                "findings": [
                    {
                        "id": "F-004",
                        "fp": "fp004",
                        "file": "./src\\redact.py",
                        "start_line": 20,
                        "end_line": 24,
                        "severity": "P1",
                        "category": "Secret_Leak",
                        "title": "Second regex issue",
                        "claim": "Still leaks",
                        "diff_scope": "in_diff",
                        "status": "addressed",
                        "round_introduced": 2,
                        "related_locations": [],
                    },
                    {
                        "id": "F-001",
                        "fp": "fp001",
                        "file": "src/redact.py",
                        "start_line": 10,
                        "end_line": 12,
                        "severity": "P1",
                        "category": "secret-leak",
                        "title": "First regex issue",
                        "claim": "Leaks token",
                        "diff_scope": "in_diff",
                        "status": "addressed",
                        "round_introduced": 1,
                        "related_locations": [],
                    },
                    {
                        "id": "F-002",
                        "fp": "fp002",
                        "file": "src/redact.py",
                        "start_line": 15,
                        "end_line": 16,
                        "severity": "P2",
                        "category": "secret-leak",
                        "title": "Non-blocking P2 under strictness=2",
                        "claim": "Minor",
                        "diff_scope": "in_diff",
                        "status": "addressed",
                        "round_introduced": 1,
                        "related_locations": [],
                    },
                    {
                        "id": "F-003",
                        "fp": "fp003",
                        "file": "src/redact.py",
                        "start_line": 30,
                        "end_line": 32,
                        "severity": "P1",
                        "category": "secret-leak",
                        "title": "Open from round 2",
                        "claim": "Being fixed now",
                        "diff_scope": "in_diff",
                        "status": "open",
                        "round_introduced": 2,
                        "related_locations": [],
                    },
                    {
                        "id": "F-005",
                        "fp": "fp005",
                        "file": "src/other.py",
                        "start_line": 5,
                        "end_line": 5,
                        "severity": "P1",
                        "category": "logic",
                        "title": "Dismissed item",
                        "claim": "Not a bug",
                        "diff_scope": "in_diff",
                        "status": "dismissed",
                        "round_introduced": 1,
                        "related_locations": [],
                    },
                ],
            },
            "base_suppressed_rules_md": "",
            "base_noise_memory": {"version": 1, "patterns": []},
            "checkout": {"checkout_path": "/tmp/demo", "graph_project_name": "demo"},
        }

        empty_clustered = cluster_pass1_findings([])
        dossier_s2 = build_pass2_dossier(empty_clustered, preflight, {})
        ctx_s2 = dossier_s2["review_context"]
        self.assertEqual(ctx_s2["round"], 3)
        self.assertEqual(
            ctx_s2["prior_addressed_buckets"],
            [
                {
                    "file": "src/redact.py",
                    "category": "secret-leak",
                    "addressed_count": 2,
                    "items": [
                        {"id": "F-001", "round_introduced": 1},
                        {"id": "F-004", "round_introduced": 2},
                    ],
                }
            ],
        )
        # Open prior finding F-003 stays in open_prior_findings so Pass 2 sees items fixed in this round.
        self.assertEqual([f["id"] for f in ctx_s2["open_prior_findings"]], ["F-003"])

        # Under strictness=1, addressed in_diff P2 (F-002) IS blocking and included; outside_diff P2 is not.
        preflight_s1 = json.loads(json.dumps(preflight))
        preflight_s1["config"]["strictness"] = 1
        preflight_s1["prior_state"]["findings"].append(
            {
                "id": "F-006",
                "fp": "fp006",
                "file": "src/redact.py",
                "start_line": 40,
                "end_line": 41,
                "severity": "P2",
                "category": "secret-leak",
                "title": "Outside diff P2",
                "claim": "Advisory",
                "diff_scope": "outside_diff",
                "status": "addressed",
                "round_introduced": 1,
                "related_locations": [],
            }
        )
        dossier_s1 = build_pass2_dossier(empty_clustered, preflight_s1, {})
        self.assertEqual(
            dossier_s1["review_context"]["prior_addressed_buckets"],
            [
                {
                    "file": "src/redact.py",
                    "category": "secret-leak",
                    "addressed_count": 3,
                    "items": [
                        {"id": "F-001", "round_introduced": 1},
                        {"id": "F-002", "round_introduced": 1},
                        {"id": "F-004", "round_introduced": 2},
                    ],
                }
            ],
        )

        # Fallback when preflight omits top-level "round" and zero open priors -> can_skip_pass2 stays True.
        preflight_no_open = json.loads(json.dumps(preflight))
        del preflight_no_open["round"]
        preflight_no_open["prior_state"]["findings"] = [
            f for f in preflight_no_open["prior_state"]["findings"] if f["status"] == "addressed"
        ]
        dossier_skip = build_pass2_dossier(empty_clustered, preflight_no_open, {})
        self.assertEqual(dossier_skip["review_context"]["round"], 3)
        self.assertTrue(dossier_skip["can_skip_pass2"])
        self.assertEqual(len(dossier_skip["review_context"]["prior_addressed_buckets"]), 1)


if __name__ == "__main__":
    unittest.main()
