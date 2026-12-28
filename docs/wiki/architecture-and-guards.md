---
title: 架构分层与机器守卫
category: 架构与治理
summary: 方案选型、L0–L4 五层单向 DAG、基线安全边界、可插拔 SCM 适配与 ARCH-001–008 守卫棘轮
---

# 架构分层与机器守卫

## 1. 核心架构选型

本系统采用 **三 Skill 编排 + 零外部依赖 Python 3.10+ 确定性核心 CLI（`core/`）+ 可插拔 `SCMAdapter`** 架构：

- **LLM 负责推理与证据检索**：经 `codebase-memory-mcp` 执行多跳调用链侦探查询、Pass 1 并行切片召回、Pass 2 仅过滤对抗证伪、Skill 2 人类回复意图分类以及 Skill 3 检视意见读码评估与定向修复。
- **确定性核心负责不变量与平台解耦**：统一通过 `code-swarm-review <subcommand>`（本地开发兼容 `python3 -m core.cli <subcommand>`）执行 Worktree 隔离、图耦合切片硬边界（`<= 10` 文件且 `<= 499` 变更行）、指纹编解码、分级异议同步、`1–5` 确定性评分、结构化降级渲染、跨 PR 记忆幂等持久化以及 SCM 适配。
- **已否决方案**：
  - 纯 Markdown Prompt 方案：LLM 无法稳定守住行数/文件数硬边界与跨轮指纹一致性，且平台调用散落自然语言无法跑契约测试。
  - 独立本地 MCP Server 方案：显著抬高开发者本机与每日 Cron 宿主的部署运维成本；若未来需要，可将现有 `core/` 零改造包装为 MCP Server。

## 2. L0–L4 五层单向 DAG

`core/` 划分为 5 个严格单向依赖层（零循环依赖、无未登记孤儿模块）：

| 层级 | 模块清单 | 允许依赖 | 物理约束与职责边界 |
| :--- | :--- | :--- | :--- |
| **L0 绝对叶子与契约** | `models.py`, `fingerprints.py`, `config_schema.py`, `scm/base.py` | 仅 L0 内部单向 | 绝对纯化：禁 `subprocess`/`os`/`shutil`/`importlib`/磁盘 IO/`datetime.now`；公开 `SerializableModel` 与 `Literal` 运行时枚举校验 |
| **L1 底层边界与基础设施** | `git_ops.py`, `io_ops.py`, `config.py`, `worktree.py`, `memory_store.py`, `scm/__init__.py` | L0 + L1 底座 | `git` 子进程调用唯一收口于 `git_ops.py`；原子文件/JSON 读写收口于 `io_ops.py`；`shutil.rmtree` 收口于 `worktree.py`；`config.py` re-export L0 Schema 保持兼容 |
| **L2 纯核心引擎** | `slicing_graph.py`, `slicer_tracks.py`, `pass2_ops.py` → `slicer.py` → `state.py` → `scoring.py` / `review_comments.py` / `memory.py` → `renderer.py` | 仅 L0 + L2 有序子层 | 100% 离线确定性：禁依赖 L1/L3/L4，禁 `subprocess`/磁盘 IO/`datetime.now`，路径仅使用 `PurePosixPath` |
| **L3 外部平台适配层** | `scm/github_queries.py`, `scm/github.py`, `scm/intranet_template.py` | L0 + L1 + L3 | `gh` CLI 与其子进程严格隔离在 `scm/github.py`；禁止反向依赖 L2/L4 |
| **L4 编排入口** | `cli.py`, `publish_ops.py`, `resolve_ops.py` | L0–L3 | 统一经 L1 边界完成 Git/IO 编排，禁止裸 `git` `subprocess` 与跨模块私有符号导入 |

> 演进：[2026-12-25] 将初版 15 模块扁平依赖重构为 L0–L4 五层单向 DAG，抽离 `config_schema.py`/`git_ops.py`/`io_ops.py`，彻底消除纯计算层对 IO 模块的间接污染与跨模块私有导入。

## 3. 基线安全边界（Base-Branch Policy）

被审查仓库中的持久化配置与临时产物严格分离：

- **提交入库文件（`.csr/`）**：`.csr/config.json`、`.csr/rules.md`、`.csr/noise-memory.json`。
- **临时运行产物（`.gitignore` 忽略，存于主仓 `.csr/`）**：`.csr/worktrees/`、`.csr/runs/`、`.csr/feedback/`、`.csr/reports/`。
- **基线读取红线**：在 `swarm-review` 全流程中，`.csr/config.json`（含 `auto_approve`、`strictness`、`ignore_patterns`、`constitution_files`、`auto_resolve_addressed`）、`.csr/rules.md`、基线正向宪法文件（如 `AGENTS.md`）与 `.csr/noise-memory.json` **必须通过 `git cat-file` 从 PR `base_sha` 读取**，严禁从 PR head 或临时 worktree 磁盘加载（防止 PR 篡改自身审查规则或放宽 `auto_approve`）。`memory_store.split_rules_md` 与 `config.load_base_constitution` 将正向规则与自动噪音抑制区块确定性分流。当 `base_sha` 已传入但目标文件在基线不存在时，返回安全默认值，绝不回退读工作区文件。
- **插件安全**：加载外部 `scm.plugin_module` 时同样受基线配置约束；在 `base_sha` 拉取前拒绝执行未验证工作区插件，除非显式传入 `--trust-working-tree-plugin`。

## 4. 可插拔 SCM 适配层

所有 Git 托管平台交互均通过 `core/scm/base.py:SCMAdapter` ABC 完成，由 `SCMCapabilities` 声明 6 项平台能力（`supports_inline_comments`、`supports_suggestions`、`supports_reactions`、`supports_thread_resolution`、`supports_comment_edit`、`supports_approve`），不支持的能力在核心层优雅降级。

- **内置实现**：`core/scm/github.py:GitHubAdapter`（唯一允许调用 `gh` CLI 的模块，覆盖 REST + 游标分页 GraphQL）。
- **零 Fork 扩展**：内网团队可通过 `.csr/config.json` 的 `scm.plugin_module: "pkg.mod:ClassName"` 动态加载外部适配器，或复制 `core/scm/intranet_template.py` 二次开发，并用 `tests/test_scm_contract.py` 中的 `SCMAdapterContractMixin` 跑完整契约验证（详见 `docs/intranet-adapter-guide.md`）。

## 5. 机器架构守卫与棘轮基线

架构不变量已沉降为 `tests/arch/test_architecture_guards.py`（纯 `unittest`，每条报错均包含 `[ARCH-XXX] 根因 + 正确替代路径`）与 `tests/arch/ratchet-baseline.json`：

- **`ARCH-001` 零第三方依赖**：`core/**` 仅允许 `sys.stdlib_module_names` 与 `core.*`。
- **`ARCH-002` 五层单向 DAG 与零环**：校验模块层登记、下游允许矩阵与零循环依赖，禁止未登记孤儿模块。
- **`ARCH-003` L0/L2 物理纯化**：拦截 L0/L2 中的 `subprocess`/`os`/`shutil`/磁盘 IO/`datetime.now`。
- **`ARCH-004` `gh` 隔离与高危能力收口**：`gh` 仅限 `core/scm/github.py`；`subprocess.*` 仅限白名单 `{core/git_ops.py, core/scm/github.py}`；全域禁 `eval`/`exec`/`os.system`/`os.popen`/`shell=True`。
- **`ARCH-005` 禁止跨模块私有导入**：拦截 `from core.xxx import _private`。
- **`ARCH-006` 类型注解与裸容器守卫**：`core/` 全量函数强制参数与返回类型注解，禁止新增未参数化 `dict`/`list`。
- **`ARCH-007` 存量棘轮基线**：锁定大文件行数上限（默认单文件上限 500 行，超限存量文件只减不增）与逃生舱（`# noqa` / `# type: ignore`）上限；任何放宽必须先征得人工同意。
- **`ARCH-008` Skills 契约守卫**：校验 `skills/*/SKILL.md` 的目录名与 `name` 一致性（仅允许 1–64 位 `a-z`/`0-9`/单连字符 `-`）、YAML frontmatter、`references/` 标准子目录与必需字段契约。
