"""Tests for PEP 621 packaging metadata, core.__version__, and CLI entrypoint."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import core
from core.cli import _normalize_argv, build_parser, main

REPO_ROOT = Path(__file__).resolve().parent.parent


def _strip_toml_comment(line: str) -> str:
    """Remove trailing '#' comments outside quoted strings."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            continue
        if ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split text by sep at top-level (outside quotes, brackets, and braces)."""
    parts: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            buf.append(ch)
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            buf.append(ch)
            continue
        if in_quote is None:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == sep and depth == 0:
                parts.append("".join(buf))
                buf = []
                continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _parse_toml_key(raw: str) -> str:
    key = raw.strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ('"', "'"):
        return str(ast.literal_eval(key))
    return key


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [
            _parse_toml_value(part)
            for part in _split_top_level(inner, ",")
            if part.strip()
        ]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        result: dict[str, Any] = {}
        if not inner:
            return result
        for part in _split_top_level(inner, ","):
            item = part.strip()
            if not item:
                continue
            k, v = _split_top_level(item, "=")
            result[_parse_toml_key(k)] = _parse_toml_value(v)
        return result
    return ast.literal_eval(val)


def _bracket_balance(text: str) -> int:
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            continue
        if in_quote is None:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
    return depth


def _parse_pyproject_stdlib(text: str) -> dict[str, Any]:
    """Minimal stdlib-only TOML subset parser for Python 3.10 fallback."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        cleaned = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not cleaned:
            continue
        if cleaned.startswith("[") and cleaned.endswith("]"):
            header = cleaned[1:-1].strip()
            target = root
            for part in _split_top_level(header, "."):
                key = _parse_toml_key(part)
                next_node = target.setdefault(key, {})
                if not isinstance(next_node, dict):
                    raise ValueError(f"TOML table conflict at {header!r}")
                target = next_node
            current = target
            continue
        key_part, eq, val_part = cleaned.partition("=")
        if not eq:
            raise ValueError(f"Unexpected TOML line: {cleaned!r}")
        value_buf = val_part.strip()
        while _bracket_balance(value_buf) > 0 and idx < len(lines):
            next_cleaned = _strip_toml_comment(lines[idx]).strip()
            idx += 1
            if next_cleaned:
                value_buf = f"{value_buf} {next_cleaned}"
        current[_parse_toml_key(key_part)] = _parse_toml_value(value_buf)
    return root


def _load_pyproject(path: Path) -> dict[str, Any]:
    """Load pyproject.toml using tomllib on Python 3.11+ or stdlib fallback on 3.10."""
    text = path.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(text)
    return _parse_pyproject_stdlib(text)


class TestPackagingMetadataAndEntrypoint(unittest.TestCase):
    def test_pyproject_pep621_metadata_and_setuptools_packages(self) -> None:
        pyproject_path = REPO_ROOT / "pyproject.toml"
        pyproject_text = pyproject_path.read_text(encoding="utf-8")
        loaded = _load_pyproject(pyproject_path)
        fallback = _parse_pyproject_stdlib(pyproject_text)

        self.assertEqual(fallback, loaded)

        for label, data in (("primary", loaded), ("stdlib-fallback", fallback)):
            with self.subTest(parser=label):
                build_system = data.get("build-system", {})
                self.assertEqual(build_system.get("build-backend"), "setuptools.build_meta")
                self.assertIn("setuptools>=68", build_system.get("requires", []))

                project = data.get("project", {})
                self.assertEqual(project.get("name"), "code-swarm-review")
                self.assertEqual(project.get("version"), core.__version__)
                self.assertEqual(project.get("requires-python"), ">=3.10")
                self.assertEqual(project.get("dependencies"), [])
                self.assertEqual(project.get("readme"), "README.md")
                self.assertEqual(project.get("license"), {"text": "MIT"})
                self.assertEqual(
                    project.get("scripts"),
                    {"code-swarm-review": "core.cli:main"},
                )

                packages_find = (
                    data.get("tool", {})
                    .get("setuptools", {})
                    .get("packages", {})
                    .get("find", {})
                )
                self.assertEqual(packages_find.get("include"), ["core*"])

    def test_gitignore_ignores_packaging_build_artifacts(self) -> None:
        gitignore_lines = [
            line.strip()
            for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        ]
        for pattern in ("build/", "dist/", "*.egg-info/"):
            self.assertIn(pattern, gitignore_lines)

    def test_cli_prog_and_version_flag(self) -> None:
        parser = build_parser()
        self.assertEqual(parser.prog, "code-swarm-review")

        proc = subprocess.run(
            [sys.executable, "-m", "core.cli", "--version"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"code-swarm-review {core.__version__}")

    def test_cli_main_no_args_returns_int_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            missing_preflight = tmp_dir / "does-not-exist.json"
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    ["code-swarm-review", "cleanup", "--preflight", str(missing_preflight)],
                ),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc_err = main()
            self.assertIsInstance(rc_err, int)
            self.assertEqual(rc_err, 1)
            self.assertTrue(stderr_buf.getvalue().strip())

            empty_pass1_dir = tmp_dir / "pass1"
            empty_pass1_dir.mkdir()
            out_path = tmp_dir / "clustered.json"
            stdout_buf = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "code-swarm-review",
                        "prepare-pass2",
                        "--pass1-dir",
                        str(empty_pass1_dir),
                        "--out",
                        str(out_path),
                    ],
                ),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc_ok = main()
            self.assertIsInstance(rc_ok, int)
            self.assertEqual(rc_ok, 0)
            self.assertTrue(out_path.is_file())
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(payload.get("raw_count"), 0)

        with mock.patch.object(
            sys,
            "argv",
            [
                "code-swarm-review",
                "sync-fetch",
                "--target-branch",
                "main",
                "--tz-offset",
                "-08:00",
            ],
        ):
            self.assertEqual(
                _normalize_argv(None),
                ["sync-fetch", "--target-branch", "main", "--tz-offset=-08:00"],
            )


if __name__ == "__main__":
    unittest.main()
