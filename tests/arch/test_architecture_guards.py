"""Architecture & Skill Contract Guards (ARCH-001 through ARCH-008).

Every failure message includes `[ARCH-XXX]`, root cause, and actionable remediation path.
"""

from __future__ import annotations

import ast
import io
import json
import re
import sys
import tokenize
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_DIR = REPO_ROOT / "core"
BASELINE_PATH = Path(__file__).resolve().parent / "ratchet-baseline.json"

# 5-layer unidirectional DAG aligned with Layer 1 architecture blueprint (#5).
MODULE_LAYERS: dict[str, str] = {
    # L0: Pure domain models, fingerprints, config schema, SCM ABC
    "core": "L0",
    "core.models": "L0",
    "core.fingerprints": "L0",
    "core.config_schema": "L0",
    "core.scm.base": "L0",
    # L1: Low-level boundaries & infrastructure (git subprocess, atomic IO, config loader, worktree, plugin registry)
    "core.git_ops": "L1",
    "core.io_ops": "L1",
    "core.config": "L1",
    "core.worktree": "L1",
    "core.memory_store": "L1",
    "core.scm": "L1",
    # L2: Pure deterministic engines (offline, zero IO/subprocess/wall-clock)
    "core.slicing_graph": "L2",
    "core.slicer_tracks": "L2",
    "core.slicer_packing": "L2",
    "core.pass2_dossier": "L2",
    "core.pass2_ops": "L2",
    "core.slicer": "L2",
    "core.state": "L2",
    "core.review_comments": "L2",
    "core.scoring": "L2",
    "core.memory": "L2",
    "core.renderer": "L2",
    # L3: External SCM platform adapters
    "core.scm.github_queries": "L3",
    "core.scm.github": "L3",
    "core.scm.intranet_template": "L3",
    # L4: CLI orchestration entrypoint & publish helpers
    "core.publish_ops": "L4",
    "core.resolve_ops": "L4",
    "core.cli": "L4",
}

ALLOWED_DOWNSTREAM: dict[str, frozenset[str]] = {
    "L0": frozenset({"L0"}),
    "L1": frozenset({"L0", "L1"}),
    "L2": frozenset({"L0", "L2"}),
    "L3": frozenset({"L0", "L1", "L3"}),
    "L4": frozenset({"L0", "L1", "L2", "L3", "L4"}),
}

# Intra-L2 unidirectional order (higher rank may depend on lower rank, never reverse).
L2_ORDER: dict[str, int] = {
    "core.slicing_graph": 0,
    "core.slicer_tracks": 0,
    "core.slicer_packing": 0,
    "core.pass2_dossier": 0,
    "core.pass2_ops": 0,
    "core.slicer": 1,
    "core.state": 2,
    "core.review_comments": 3,
    "core.scoring": 3,
    "core.memory": 3,
    "core.renderer": 4,
}

PURE_FORBIDDEN_IMPORTS: frozenset[str] = frozenset(
    {
        "subprocess",
        "shutil",
        "os",
        "importlib",
        "tempfile",
        "socket",
        "http",
    }
)

PURE_FORBIDDEN_SUBMODULES: frozenset[str] = frozenset(
    {
        "urllib.request",
        "urllib.error",
    }
)

PURE_ALLOWED_PATHLIB_NAMES: frozenset[str] = frozenset(
    {
        "PurePath",
        "PurePosixPath",
        "PureWindowsPath",
    }
)

PURE_FORBIDDEN_IO_METHODS: frozenset[str] = frozenset(
    {
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "mkdir",
        "unlink",
        "rmdir",
        "touch",
        "iterdir",
        "rglob",
    }
)

SUBPROCESS_ALLOWED_FILES: frozenset[str] = frozenset(
    {
        "core/git_ops.py",
        "core/scm/github.py",
    }
)

ESCAPE_HATCH_RE = re.compile(
    r"#\s*(?:(?:ruff:\s*)?noqa|type:\s*ignore|mypy:\s*ignore-errors)\b",
    re.IGNORECASE,
)
BARE_CONTAINER_NAMES: frozenset[str] = frozenset({"dict", "list"})


def _path_to_module(py_file: Path) -> str:
    rel = py_file.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _iter_core_py_files() -> list[Path]:
    return sorted(CORE_DIR.rglob("*.py"))


def _emit_with_parent_packages(
    target: str, lineno: int, results: list[tuple[str, int]]
) -> None:
    """Emit target and any implicit parent packages (e.g., core.scm.base -> core.scm)."""
    results.append((target, lineno))
    parts = target.split(".")
    for idx in range(len(parts) - 1, 1, -1):
        parent = ".".join(parts[:idx])
        if parent in MODULE_LAYERS:
            results.append((parent, lineno))


def _resolve_internal_imports(py_file: Path, tree: ast.AST) -> list[tuple[str, int]]:
    """Return list of (target_module_name, lineno) for imports targeting `core.*`."""
    current_mod = _path_to_module(py_file)
    is_pkg = py_file.name == "__init__.py"
    pkg_parts = current_mod.split(".") if is_pkg else current_mod.split(".")[:-1]
    results: list[tuple[str, int]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "core" or alias.name.startswith("core."):
                    _emit_with_parent_packages(alias.name, node.lineno, results)
        elif isinstance(node, ast.ImportFrom):
            target = ""
            if node.level == 0:
                if node.module and (node.module == "core" or node.module.startswith("core.")):
                    target = node.module
            else:
                up = node.level - 1
                base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else list(pkg_parts)
                candidate = ".".join(base_parts + ([node.module] if node.module else []))
                if candidate == "core" or candidate.startswith("core."):
                    target = candidate
            if target:
                _emit_with_parent_packages(target, node.lineno, results)
                for alias in node.names:
                    if alias.name != "*":
                        _emit_with_parent_packages(f"{target}.{alias.name}", node.lineno, results)
    return results


def _count_escape_hatches(source: str) -> int:
    count = 0
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT and ESCAPE_HATCH_RE.search(tok.string):
            count += 1
    return count


class TestArchitectureGuards(unittest.TestCase):
    def test_arch_001_stdlib_only_core(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        violations: list[str] = []
        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in stdlib and top != "core":
                            violations.append(
                                f"[ARCH-001] {rel}:{node.lineno} 导入了非标准库模块 `{alias.name}`。"
                                "根因：core/ 必须保持零外部运行时依赖；替代路径：改用 Python 3.10+ 标准库或通过 SCMAdapter 外部插件扩展。"
                            )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib and top != "core":
                        violations.append(
                            f"[ARCH-001] {rel}:{node.lineno} 导入了非标准库模块 `{node.module}`。"
                            "根因：core/ 必须保持零外部运行时依赖；替代路径：改用 Python 3.10+ 标准库或通过 SCMAdapter 外部插件扩展。"
                        )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_002_five_layer_dag_and_zero_cycles(self) -> None:
        violations: list[str] = []
        graph: dict[str, set[str]] = {}

        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            mod = _path_to_module(py_file)
            if mod not in MODULE_LAYERS:
                violations.append(
                    f"[ARCH-002] 未登记的孤儿模块 `{mod}` ({rel})。"
                    "根因：新增模块未声明所属架构层；替代路径：在 tests/arch/test_architecture_guards.py 的 MODULE_LAYERS 中登记正确层级（L0–L4）。"
                )
                continue

            src_layer = MODULE_LAYERS[mod]
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            deps: set[str] = set()
            for target, lineno in _resolve_internal_imports(py_file, tree):
                if target == mod:
                    continue
                resolved = target
                while resolved not in MODULE_LAYERS and "." in resolved:
                    resolved = resolved.rsplit(".", 1)[0]
                if resolved not in MODULE_LAYERS:
                    continue
                deps.add(resolved)
                dst_layer = MODULE_LAYERS[resolved]
                if dst_layer not in ALLOWED_DOWNSTREAM[src_layer]:
                    violations.append(
                        f"[ARCH-002] {rel}:{lineno} 违规跨层依赖 `{mod}`({src_layer}) -> `{resolved}`({dst_layer})。"
                        f"根因：{src_layer} 仅允许依赖 {sorted(ALLOWED_DOWNSTREAM[src_layer])}；"
                        "替代路径：将共享契约下沉至 L0（models/config_schema），或通过函数参数从上层注入。"
                    )
                elif (
                    src_layer == "L2"
                    and dst_layer == "L2"
                    and L2_ORDER.get(mod, 0) <= L2_ORDER.get(resolved, 0)
                ):
                    violations.append(
                        f"[ARCH-002] {rel}:{lineno} 违规 L2 反向依赖 `{mod}` -> `{resolved}`。"
                        "根因：L2 内部须遵循 slicer -> state -> scoring/memory -> renderer 单向序；"
                        "替代路径：提取公共纯函数至下游或 L0。"
                    )
            graph[mod] = deps

        # Cycle detection via DFS 3-color marking.
        state: dict[str, int] = {}

        def dfs(node: str, trail: list[str]) -> None:
            state[node] = 1
            for nxt in sorted(graph.get(node, set())):
                if state.get(nxt, 0) == 1:
                    cycle = " -> ".join([*trail[trail.index(nxt) :], nxt])
                    violations.append(
                        f"[ARCH-002] 检测到模块循环依赖：{cycle}。"
                        "根因：循环依赖破坏可测试性与分层契约；替代路径：拆分共享类型至 L0。"
                    )
                elif state.get(nxt, 0) == 0:
                    dfs(nxt, [*trail, nxt])
            state[node] = 2

        for mod in sorted(graph):
            if state.get(mod, 0) == 0:
                dfs(mod, [mod])

        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_003_l0_and_l2_physical_purity(self) -> None:
        violations: list[str] = []
        for py_file in _iter_core_py_files():
            mod = _path_to_module(py_file)
            layer = MODULE_LAYERS.get(mod)
            if layer not in {"L0", "L2"}:
                continue
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if (
                            top in PURE_FORBIDDEN_IMPORTS
                            or alias.name in PURE_FORBIDDEN_SUBMODULES
                            or alias.name == "urllib"
                        ):
                            violations.append(
                                f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止导入 `{alias.name}`。"
                                "根因：L0/L2 必须 100% 离线确定性；替代路径：将 IO/子进程迁至 L1（git_ops/io_ops/memory_store）并由 L4 注入数据。"
                            )
                        elif top == "pathlib":
                            violations.append(
                                f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止直接 `import pathlib`。"
                                "根因：pathlib.Path 绑定宿主机文件系统；替代路径：纯路径运算请显式 `from pathlib import PurePosixPath`。"
                            )
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top in PURE_FORBIDDEN_IMPORTS or node.module in PURE_FORBIDDEN_SUBMODULES:
                        violations.append(
                            f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止从 `{node.module}` 导入。"
                            "根因：L0/L2 必须 100% 离线确定性；替代路径：将 IO/子进程迁至 L1 并由 L4 注入数据。"
                        )
                    elif node.module == "urllib":
                        for alias in node.names:
                            if alias.name != "parse":
                                violations.append(
                                    f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止 `from urllib import {alias.name}`。"
                                    "根因：仅允许纯字符串模块 `urllib.parse`；替代路径：网络 IO 迁至 L1/L3。"
                                )
                    elif node.module == "pathlib":
                        for alias in node.names:
                            if alias.name not in PURE_ALLOWED_PATHLIB_NAMES:
                                violations.append(
                                    f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止导入 `pathlib.{alias.name}`。"
                                    "根因：具体 Path 类绑定宿主机文件系统；替代路径：纯路径运算改用 `PurePosixPath`，磁盘 IO 迁至 L1。"
                                )
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "open":
                        violations.append(
                            f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止调用 `open()`。"
                            "根因：纯计算层禁止直接文件 IO；替代路径：移至 core/io_ops.py 或 core/memory_store.py。"
                        )
                    elif isinstance(node.func, ast.Attribute):
                        if node.func.attr in PURE_FORBIDDEN_IO_METHODS:
                            violations.append(
                                f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止磁盘 IO 调用 `.{node.func.attr}()`。"
                                "根因：纯计算层禁止隐式读写磁盘；替代路径：移至 L1 基础设施层。"
                            )
                        elif node.func.attr in {"now", "utcnow", "today"} and (
                            (
                                isinstance(node.func.value, ast.Name)
                                and node.func.value.id in {"datetime", "date"}
                            )
                            or (
                                isinstance(node.func.value, ast.Attribute)
                                and node.func.value.attr in {"datetime", "date"}
                            )
                        ):
                            owner = (
                                node.func.value.id
                                if isinstance(node.func.value, ast.Name)
                                else node.func.value.attr
                            )
                            violations.append(
                                f"[ARCH-003] {rel}:{node.lineno}（{layer} 纯化层）禁止隐式系统时钟 `{owner}.{node.func.attr}()`。"
                                "根因：隐式时钟破坏确定性测试；替代路径：将时间戳作为显式参数从 L4 传入。"
                            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_004_gh_isolation_and_dangerous_apis(self) -> None:
        violations: list[str] = []
        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            src = py_file.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel)

            if rel != "core/scm/github.py" and ('"gh"' in src or "'gh'" in src):
                violations.append(
                    f"[ARCH-004] {rel} 硬编码了 `gh` CLI。"
                    "根因：SCM 平台调用必须解耦；替代路径：通过 core/scm/base.py 的 SCMAdapter 接口调用，仅 core/scm/github.py 可直接调用 gh。"
                )

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "subprocess" and rel not in SUBPROCESS_ALLOWED_FILES:
                            violations.append(
                                f"[ARCH-004] {rel}:{node.lineno} 导入了 `subprocess`。"
                                f"根因：子进程调用仅限收口白名单 {sorted(SUBPROCESS_ALLOWED_FILES)}；"
                                "替代路径：Git 命令改用 core/git_ops.py，GitHub API 改用 core/scm/github.py。"
                            )
                elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                    if rel not in SUBPROCESS_ALLOWED_FILES:
                        violations.append(
                            f"[ARCH-004] {rel}:{node.lineno} 导入了 `subprocess`。"
                            f"根因：子进程调用仅限收口白名单 {sorted(SUBPROCESS_ALLOWED_FILES)}；"
                            "替代路径：Git 命令改用 core/git_ops.py。"
                        )
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
                        violations.append(
                            f"[ARCH-004] {rel}:{node.lineno} 禁止调用高危动态执行 `{node.func.id}()`。"
                            "替代路径：改用显式数据解析或 importlib 白名单加载。"
                        )
                    elif (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr in {"system", "popen"}
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "os"
                    ):
                        violations.append(
                            f"[ARCH-004] {rel}:{node.lineno} 禁止调用 `os.{node.func.attr}()`。"
                            "替代路径：使用 core/git_ops.py 的参数列表子进程封装（shell=False）。"
                        )
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            violations.append(
                                f"[ARCH-004] {rel}:{node.lineno} 禁止 `shell=True`。"
                                "根因：存在命令注入风险；替代路径：传参列表并使用默认 shell=False。"
                            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_005_no_cross_module_private_imports(self) -> None:
        violations: list[str] = []
        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (
                    node.level > 0
                    or (
                        node.module is not None
                        and (node.module == "core" or node.module.startswith("core."))
                    )
                ):
                    mod_label = f"{'.' * node.level}{node.module or ''}"
                    for alias in node.names:
                        if alias.name.startswith("_") and not (
                            alias.name.startswith("__") and alias.name.endswith("__")
                        ):
                            violations.append(
                                f"[ARCH-005] {rel}:{node.lineno} 跨模块导入私有符号 `{mod_label}.{alias.name}`。"
                                "根因：跨模块依赖私有实现会导致脆弱耦合；替代路径：将其提升为目标模块的公开 API（去掉前导下划线）。"
                            )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_006_type_annotations_and_no_bare_containers(self) -> None:
        violations: list[str] = []

        def _find_bare_containers(ann: ast.AST | None) -> list[str]:
            if ann is None:
                return []
            found: list[str] = []
            # Walk annotation while skipping the `.value` of ast.Subscript (e.g. `dict[str, Any]` is valid).
            stack: list[ast.AST] = [ann]
            while stack:
                cur = stack.pop()
                if isinstance(cur, ast.Subscript):
                    stack.append(cur.slice)
                    continue
                if isinstance(cur, ast.Name) and cur.id in BARE_CONTAINER_NAMES:
                    found.append(cur.id)
                else:
                    stack.extend(ast.iter_child_nodes(cur))
            return found

        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    all_args = [
                        *node.args.posonlyargs,
                        *node.args.args,
                        *node.args.kwonlyargs,
                    ]
                    if node.args.vararg:
                        all_args.append(node.args.vararg)
                    if node.args.kwarg:
                        all_args.append(node.args.kwarg)
                    for arg in all_args:
                        if arg.arg in {"self", "cls"}:
                            continue
                        if arg.annotation is None:
                            violations.append(
                                f"[ARCH-006] {rel}:{node.lineno} 函数 `{node.name}` 参数 `{arg.arg}` 缺少类型注解。"
                                "替代路径：补全 Python 3.10+ 类型注解。"
                            )
                        else:
                            for bare in _find_bare_containers(arg.annotation):
                                violations.append(
                                    f"[ARCH-006] {rel}:{node.lineno} 函数 `{node.name}` 参数 `{arg.arg}` 使用了裸容器 `{bare}`。"
                                    "替代路径：显式参数化类型（如 `dict[str, Any]` / `list[str]`）。"
                                )
                    if node.returns is None:
                        violations.append(
                            f"[ARCH-006] {rel}:{node.lineno} 函数 `{node.name}` 缺少返回类型注解。"
                            "替代路径：显式标注返回类型（无返回值标注 `-> None`）。"
                        )
                    else:
                        for bare in _find_bare_containers(node.returns):
                            violations.append(
                                f"[ARCH-006] {rel}:{node.lineno} 函数 `{node.name}` 返回值使用了裸容器 `{bare}`。"
                                "替代路径：显式参数化类型（如 `dict[str, Any]` / `list[str]`）。"
                            )
                elif isinstance(node, ast.AnnAssign):
                    for bare in _find_bare_containers(node.annotation):
                        violations.append(
                            f"[ARCH-006] {rel}:{node.lineno} 类型声明使用了裸容器 `{bare}`。"
                            "替代路径：显式参数化类型（如 `dict[str, Any]` / `list[dict[str, Any]]`）。"
                        )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_007_ratchet_baseline_lines_and_escape_hatches(self) -> None:
        self.assertTrue(
            BASELINE_PATH.is_file(),
            f"[ARCH-007] 缺少棘轮基线文件 {BASELINE_PATH}。",
        )
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        default_max: int = int(baseline["defaultMaxSourceLines"])
        file_max: dict[str, int] = baseline.get("fileMaxLines", {})
        escape_max: dict[str, int] = baseline.get("escapeHatchesMax", {})

        violations: list[str] = []
        for py_file in _iter_core_py_files():
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            text = py_file.read_text(encoding="utf-8")
            line_count = len(text.splitlines())
            max_lines = int(file_max.get(rel, default_max))
            if line_count > max_lines:
                violations.append(
                    f"[ARCH-007] {rel} 行数为 {line_count}，超过棘轮上限 {max_lines}。"
                    "根因：巨型文件降低 AI 上下文信噪比；替代路径：拆分职责到独立子模块（放宽基线须先征得人工同意）。"
                )
            hatches = _count_escape_hatches(text)
            max_hatches = int(escape_max.get(rel, 0))
            if hatches > max_hatches:
                violations.append(
                    f"[ARCH-007] {rel} 含 {hatches} 处逃生舱注释（# noqa / # type: ignore），超过棘轮上限 {max_hatches}。"
                    "替代路径：修复静态检查根因（例如用 `__all__` 替代 `# noqa: F401`），禁止新增屏蔽注释。"
                )
        self.assertEqual(violations, [], "\n".join(violations))

    def test_arch_008_skills_contract(self) -> None:
        violations: list[str] = []
        name_re = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        expected_skills = ("csr-swarm-review", "csr-review-feedback-sync", "csr-pr-comment-resolver")
        skills_dir = REPO_ROOT / "skills"
        actual_dirs = sorted(p.name for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.is_dir() else []

        for skill in expected_skills:
            if skill not in actual_dirs:
                violations.append(
                    f"[ARCH-008] 缺少 Skill 目录：skills/{skill}/。"
                    "替代路径：确保 `skills/<skill>/SKILL.md` 存在且目录名与 `name` 一致。"
                )

        for skill in actual_dirs:
            if len(skill) > 64 or not name_re.match(skill):
                violations.append(
                    f"[ARCH-008] Skill 目录名 `skills/{skill}/` 不符合 Agent Skills 规范（仅允许 1–64 位 `a-z`/`0-9`/单连字符 `-`）。"
                )
            skill_doc = skills_dir / skill / "SKILL.md"
            if not skill_doc.is_file():
                violations.append(
                    f"[ARCH-008] 缺少 Skill 契约文件：{skill_doc.relative_to(REPO_ROOT)}。"
                    "替代路径：确保 `skills/<skill>/SKILL.md` 存在且符合 Skill 契约。"
                )
                continue
            text = skill_doc.read_text(encoding="utf-8")
            if not text.startswith("---\n"):
                violations.append(f"[ARCH-008] {skill_doc} 缺少 YAML frontmatter 起始标记 `---`。")
                continue
            end_idx = text.find("\n---\n", 4)
            if end_idx == -1:
                violations.append(f"[ARCH-008] {skill_doc} 缺少 YAML frontmatter 结束标记 `---`。")
                continue
            frontmatter = text[4:end_idx]
            name_match = re.search(r"^name:\s*(.+?)\s*$", frontmatter, re.MULTILINE)
            if name_match is None:
                violations.append(f"[ARCH-008] {skill_doc} frontmatter 缺少 `name` 字段。")
            else:
                declared_name = name_match.group(1)
                if len(declared_name) > 64 or not name_re.match(declared_name):
                    violations.append(
                        f"[ARCH-008] {skill_doc} frontmatter `name: {declared_name}` 不符合 Agent Skills 规范（仅允许 1–64 位 `a-z`/`0-9`/单连字符 `-`）。"
                    )
                if declared_name != skill:
                    violations.append(
                        f"[ARCH-008] {skill_doc} frontmatter `name: {declared_name}` 与目录名 `{skill}` 不一致。"
                    )
            if "description: Use when " not in frontmatter:
                violations.append(
                    f"[ARCH-008] {skill_doc} frontmatter `description` 须以 `Use when ` 开头以触发 Skill 路由。"
                )
            if (skills_dir / skill / "prompts").exists():
                violations.append(
                    f"[ARCH-008] {skills_dir / skill / 'prompts'} 使用了非标准子目录名 `prompts/`，请迁至 `references/`。"
                )
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
