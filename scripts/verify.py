#!/usr/bin/env python3
"""Full verification gate with verify-pass-tree stamp and structured JSON report.

Order:
1. Record working-tree cleanliness and HEAD^{tree} before running checks.
2. Run fast inner-loop checks (`scripts/check.py --guards-only`).
3. Run full unittest suite under CI-parity strict warnings (`-W error`) and `LC_ALL=C LANG=C`.
4. Run docs & LLM Wiki zero-residue gate (`scripts/check_pr_docs.py --head HEAD`).
5. Emit structured summary (and optional `--json-out` artifact).
6. If unskipped and working tree remained clean with unchanged HEAD^{tree},
   write tree SHA to `git rev-parse --git-path verify-pass-tree`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent


def get_verify_stamp_path(cwd: Path = REPO_ROOT) -> Path:
    raw = subprocess.check_output(
        ["git", "rev-parse", "--git-path", "verify-pass-tree"],
        cwd=cwd,
        text=True,
        encoding="utf-8",
    ).strip()
    path = Path(raw)
    return path if path.is_absolute() else (cwd / path).resolve()


def current_head_tree(cwd: Path = REPO_ROOT) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=cwd,
        text=True,
        encoding="utf-8",
    ).strip()


def is_working_tree_clean(cwd: Path = REPO_ROOT) -> bool:
    output = subprocess.check_output(
        ["git", "-c", "core.quotepath=false", "status", "--porcelain"],
        cwd=cwd,
        text=True,
        encoding="utf-8",
    )
    return len(output.strip()) == 0


def write_verify_stamp(
    cwd: Path = REPO_ROOT,
    *,
    expected_tree: str | None = None,
    started_clean: bool = True,
) -> Path | None:
    if not started_clean or not is_working_tree_clean(cwd):
        return None
    tree_sha = current_head_tree(cwd)
    if expected_tree is not None and tree_sha != expected_tree:
        return None
    stamp_path = get_verify_stamp_path(cwd)
    stamp_path.write_text(f"{tree_sha}\n", encoding="utf-8")
    return stamp_path


def _run_step(
    name: str,
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, float]:
    sys.stdout.write(f"\n==> [{name}] {' '.join(cmd)}\n")
    sys.stdout.flush()
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    if extra_env:
        env.update(extra_env)
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, env=env, check=False)
    elapsed = time.monotonic() - t0
    if proc.returncode == 0:
        sys.stdout.write(f"✓ 通过：{name} ({elapsed:.2f}s)\n")
    else:
        sys.stdout.write(f"✗ 失败：{name}（退出码 {proc.returncode}，耗时 {elapsed:.2f}s）\n")
    return proc.returncode, elapsed


def _load_ratchet_summary(cwd: Path = REPO_ROOT) -> dict[str, object]:
    baseline_path = cwd / "tests" / "arch" / "ratchet-baseline.json"
    if not baseline_path.is_file():
        return {}
    data = json.loads(baseline_path.read_text(encoding="utf-8"))
    file_max: dict[str, int] = data.get("fileMaxLines", {})
    headroom: dict[str, dict[str, int]] = {}
    for rel, limit in sorted(file_max.items()):
        target = cwd / rel
        if target.is_file():
            actual = len(target.read_text(encoding="utf-8").splitlines())
            headroom[rel] = {"actual": actual, "limit": limit, "margin": limit - actual}
    return {
        "defaultMaxSourceLines": data.get("defaultMaxSourceLines"),
        "trackedOversizedFiles": headroom,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run full verification gate and write verify-pass-tree stamp."
    )
    parser.add_argument(
        "--skip-ruff",
        action="store_true",
        help="Skip ruff check (disables verify-pass-tree stamp).",
    )
    parser.add_argument(
        "--skip-docs-gate",
        action="store_true",
        help="Skip git-tree zero-residue docs gate (disables verify-pass-tree stamp).",
    )
    parser.add_argument(
        "--allow-draft-rfc",
        action="store_true",
        help="Allow draft-rfc specs during docs gate (disables verify-pass-tree stamp).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write structured JSON verification summary.",
    )
    return parser


def _write_json_summary(
    json_out: str | None,
    *,
    ok: bool,
    started_clean: bool,
    stamp_written: str | None,
    total_sec: float,
    steps: list[dict[str, object]],
    cwd: Path = REPO_ROOT,
) -> None:
    if not json_out:
        return
    summary = {
        "ok": ok,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": sys.version.split()[0],
        "head_tree": current_head_tree(cwd),
        "started_clean": started_clean,
        "stamp_written": stamp_written,
        "total_elapsed_sec": round(total_sec, 3),
        "steps": steps,
        "ratchet": _load_ratchet_summary(cwd),
    }
    out_path = Path(json_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sys.stdout.write(f"已写出验证摘要产物：{out_path}\n")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    overall_start = time.monotonic()
    py = sys.executable

    started_clean = is_working_tree_clean(REPO_ROOT)
    initial_tree = current_head_tree(REPO_ROOT) if started_clean else None
    steps: list[dict[str, object]] = []

    check_cmd = [py, str(SCRIPT_DIR / "check.py"), "--guards-only"]
    if args.skip_ruff:
        check_cmd.append("--skip-ruff")
    else:
        check_cmd.append("--require-ruff")
    rc, elapsed = _run_step("内循环守卫检查", check_cmd)
    steps.append({"name": "guards", "returncode": rc, "elapsed_sec": round(elapsed, 3)})
    if rc != 0:
        _write_json_summary(
            args.json_out,
            ok=False,
            started_clean=started_clean,
            stamp_written=None,
            total_sec=time.monotonic() - overall_start,
            steps=steps,
        )
        return rc

    rc, elapsed = _run_step(
        "CI 等价全量测试（-W error + C locale）",
        [py, "-W", "error", "-m", "unittest", "discover", "-s", "tests", "-v"],
        extra_env={"LC_ALL": "C", "LANG": "C"},
    )
    steps.append({"name": "unittest_ci_parity", "returncode": rc, "elapsed_sec": round(elapsed, 3)})
    if rc != 0:
        _write_json_summary(
            args.json_out,
            ok=False,
            started_clean=started_clean,
            stamp_written=None,
            total_sec=time.monotonic() - overall_start,
            steps=steps,
        )
        return rc

    if not args.skip_docs_gate:
        docs_cmd = [py, str(SCRIPT_DIR / "check_pr_docs.py"), "--head", "HEAD"]
        if args.allow_draft_rfc:
            docs_cmd.append("--allow-draft-rfc")
        rc, elapsed = _run_step("文档与 LLM Wiki 门禁", docs_cmd)
        steps.append({"name": "docs_gate", "returncode": rc, "elapsed_sec": round(elapsed, 3)})
        if rc != 0:
            _write_json_summary(
                args.json_out,
                ok=False,
                started_clean=started_clean,
                stamp_written=None,
                total_sec=time.monotonic() - overall_start,
                steps=steps,
            )
            return rc

    total_sec = time.monotonic() - overall_start
    can_stamp = not args.skip_ruff and not args.skip_docs_gate and not args.allow_draft_rfc
    stamp_written: str | None = None
    if can_stamp:
        stamp = write_verify_stamp(
            REPO_ROOT, expected_tree=initial_tree, started_clean=started_clean
        )
        if stamp is not None:
            stamp_written = str(stamp)
            sys.stdout.write(
                f"\n✅ code-swarm-review 全量验证通过（总耗时 {total_sec:.2f}s），已写入验证印章：{stamp}\n"
            )
        else:
            sys.stdout.write(
                f"\n⚠️  code-swarm-review 全量验证通过（总耗时 {total_sec:.2f}s），但验证前后工作区存在未提交改动或 HEAD 已变更，"
                "已拒绝写入验证印章；请在干净工作区重新运行 `python3 scripts/verify.py` 以生成推送印章。\n"
            )
    else:
        sys.stdout.write(
            f"\n⚠️  code-swarm-review 部分验证通过（总耗时 {total_sec:.2f}s）；因跳过步骤或启用 draft-rfc，未写入全量验证印章。\n"
        )

    _write_json_summary(
        args.json_out,
        ok=True,
        started_clean=started_clean,
        stamp_written=stamp_written,
        total_sec=total_sec,
        steps=steps,
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
