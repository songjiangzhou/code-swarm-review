#!/usr/bin/env python3
"""Fast inner-loop verification entrypoint (Python 3.10+ stdlib only).

Runs:
1. Syntax compilation check (`py_compile`) across core/, scripts/, tests/
2. Optional `ruff check` when installed (disable with --skip-ruff)
3. Architecture & skill guards (`tests/arch/test_architecture_guards.py`)
4. CLI & Skills/Docs contract test
5. Gate script self-tests (`tests/test_scripts_gates.py`)
6. LLM Wiki health check (`scripts/check_pr_docs.py --wiki-only`)
7. Full unittest suite (`python3 -W error -m unittest discover -s tests`)
"""

from __future__ import annotations

import argparse
import os
import py_compile
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent


def _run_step(name: str, cmd: list[str], cwd: Path = REPO_ROOT) -> int:
    sys.stdout.write(f"\n==> [{name}] {' '.join(cmd)}\n")
    sys.stdout.flush()
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    elapsed = time.monotonic() - t0
    if proc.returncode == 0:
        sys.stdout.write(f"✓ 通过：{name} ({elapsed:.2f}s)\n")
    else:
        sys.stdout.write(f"✗ 失败：{name}（退出码 {proc.returncode}，耗时 {elapsed:.2f}s）\n")
    return proc.returncode


def _check_py_compile(cwd: Path = REPO_ROOT) -> int:
    sys.stdout.write("\n==> [Python 语法编译检查] py_compile core/ scripts/ tests/\n")
    t0 = time.monotonic()
    targets: list[Path] = []
    for folder in ("core", "scripts", "tests"):
        root = cwd / folder
        if root.is_dir():
            targets.extend(sorted(root.rglob("*.py")))

    errors: list[str] = []
    for path in targets:
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(str(exc))

    elapsed = time.monotonic() - t0
    if errors:
        for err in errors:
            sys.stderr.write(f"  - {err}\n")
        sys.stdout.write(f"✗ 失败：Python 语法编译检查（{len(errors)} 处错误，耗时 {elapsed:.2f}s）\n")
        return 1
    sys.stdout.write(f"✓ 通过：Python 语法编译检查（{len(targets)} 个文件，{elapsed:.2f}s）\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run fast inner-loop checks for code-swarm-review.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--guards-only",
        action="store_true",
        help="Run syntax, lint, architecture/script guards, and wiki health only.",
    )
    mode.add_argument(
        "--tests-only",
        action="store_true",
        help="Run the unittest suite only.",
    )
    parser.add_argument(
        "--skip-ruff",
        action="store_true",
        help="Skip ruff lint check even if ruff is available on PATH.",
    )
    parser.add_argument(
        "--require-ruff",
        action="store_true",
        help="Fail if ruff is not installed on PATH (used by verify.py).",
    )
    parser.add_argument(
        "--skip-wiki",
        action="store_true",
        help="Skip working-tree docs/wiki health check.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    overall_start = time.monotonic()
    py = sys.executable

    if not args.tests_only:
        rc = _check_py_compile(REPO_ROOT)
        if rc != 0:
            return rc

        if not args.skip_ruff:
            ruff_bin = shutil.which("ruff")
            if ruff_bin:
                rc = _run_step("Ruff 静态检查", [ruff_bin, "check", "core", "scripts", "tests"])
                if rc != 0:
                    return rc
            elif args.require_ruff:
                sys.stderr.write(
                    "\n✗ 失败：未检测到 `ruff`，全量验证禁止静默跳过 lint。请安装 ruff 或显式传入 --skip-ruff（将不签发印章）。\n"
                )
                return 1
            else:
                sys.stdout.write("\nℹ️  未检测到 ruff，跳过 lint（CI 与 verify.py 将强制执行 ruff check）。\n")

        rc = _run_step(
            "架构与门禁脚本守卫",
            [
                py,
                "-W",
                "error",
                "-m",
                "unittest",
                "tests.arch.test_architecture_guards",
                "tests.test_scripts_gates",
                "tests.test_cli_e2e.TestCLIEndToEnd.test_docs_skills_and_prompts_cli_contract_matches_build_parser",
            ],
        )
        if rc != 0:
            return rc

        if not args.skip_wiki:
            rc = _run_step(
                "LLM Wiki 健康检查",
                [py, str(SCRIPT_DIR / "check_pr_docs.py"), "--wiki-only"],
            )
            if rc != 0:
                return rc

    if not args.guards_only:
        rc = _run_step(
            "全量单元测试与契约/属性测试",
            [py, "-W", "error", "-m", "unittest", "discover", "-s", "tests"],
        )
        if rc != 0:
            return rc

    total = time.monotonic() - overall_start
    sys.stdout.write(f"\n✅ code-swarm-review 内循环自检通过（总耗时 {total:.2f}s）\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
