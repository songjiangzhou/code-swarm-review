#!/usr/bin/env python3
"""Install repository-managed Git hooks via core.hooksPath (Python 3.10+ stdlib only)."""

from __future__ import annotations

import argparse
import stat
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
HOOKS_REL_PATH = "scripts/git-hooks"
HOOK_NAMES = ("pre-commit", "pre-push")


def install_hooks(repo_root: Path = REPO_ROOT) -> Path:
    hooks_dir = repo_root / HOOKS_REL_PATH
    if not hooks_dir.is_dir():
        raise FileNotFoundError(f"Hooks directory not found: {hooks_dir}")

    for name in HOOK_NAMES:
        hook_path = hooks_dir / name
        if not hook_path.is_file():
            raise FileNotFoundError(f"Expected hook script missing: {hook_path}")
        mode = hook_path.stat().st_mode
        hook_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    subprocess.run(
        ["git", "config", "core.hooksPath", HOOKS_REL_PATH],
        cwd=repo_root,
        check=True,
    )
    return hooks_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install git hooks to scripts/git-hooks.")
    parser.add_argument("--repo-root", default=str(REPO_ROOT), help="Repository root directory.")
    args = parser.parse_args(argv)
    try:
        hooks_dir = install_hooks(Path(args.repo_root).resolve())
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"安装 Git Hooks 失败：{exc}\n")
        return 1
    sys.stdout.write(f"已配置 core.hooksPath={HOOKS_REL_PATH}（{hooks_dir}）。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
