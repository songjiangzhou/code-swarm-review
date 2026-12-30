# AGENTS.md

## 沟通语言与项目定位

- **沟通语言**：本仓库及运行本系统 Skill 的所有 AI 代理，在一切问答、对话交互、状态更新、设计讨论、代码审查总结/缺陷描述与最终回复中，**必须默认使用简体中文**，除非用户明确要求其他语言（代码标识符、CLI 命令、JSON 键名与协议枚举值保持原格式）。
- **项目定位**：`code-swarm-review` 是图增强、两阶段强收敛 AI 代码审查三 Skill 系统（`swarm-review`、`review-feedback-sync` 与 `pr-comment-resolver`）及可插拔 SCM 适配层。基于**零外部运行时依赖的 Python 3.10+ 确定性核心（`core/`）**与本地 `codebase-memory-mcp`，为 GitHub 与内网 Git 平台提供高召回、高准确、可收敛至 `5/5` 的 PR 审查、作者侧检视意见分诊修复闭环与每日反馈自学习。

## L0–L4 五层架构分层地图

`core/` 遵循 **5 层单向 DAG（零循环依赖、无未登记孤儿模块）**，由 `tests/arch/test_architecture_guards.py` 强制守卫：

- **`L0` 绝对叶子与契约**：`models.py`、`fingerprints.py`、`config_schema.py`、`scm/base.py`（仅允许 L0 内部单向依赖；物理纯化，严禁 `subprocess`/`os`/`shutil`/`importlib`/磁盘 IO/`datetime.now`）。
- **`L1` 底层边界与基础设施**：`git_ops.py`、`io_ops.py`、`config.py`（loader + re-export L0 Schema）、`worktree.py`、`memory_store.py`、`scm/__init__.py`。`git` 子进程调用唯一收口于 `git_ops.py`，原子文件/JSON IO 收口于 `io_ops.py`，`shutil.rmtree` 收口于 `worktree.py`。
- **`L2` 纯核心引擎**：`slicing_graph.py`、`slicer_tracks.py`、`pass2_ops.py` → `slicer.py` → `state.py` → `scoring.py` / `review_comments.py` / `memory.py` → `renderer.py`（仅允许依赖 L0 + L2 单向子层；100% 离线确定性，严禁依赖 L1/L3/L4、`subprocess`/磁盘 IO/`datetime.now`）。
- **`L3` 外部平台适配层**：`scm/github_queries.py`、`scm/github.py`、`scm/intranet_template.py`（仅允许依赖 L0 + L1 + L3；`gh` CLI 与其子进程严格隔离于 `scm/github.py`，禁止反向依赖 L2/L4）。
- **`L4` 编排入口**：`cli.py`、`publish_ops.py`、`resolve_ops.py`（允许依赖 L0–L3；统一经 L1 边界调用，禁止裸 `git` `subprocess` 与跨模块私有导入）。

## 核心工程原则与风险分级验证

- **刚刚好原则（Less is More）**：只解决当下真实需求，坚决反对过度设计——不为假想的未来提前加抽象层、配置开关或兼容路径，能删改旧代码解决就不新增并行实现，真踩坑再立规；面向个人本机工具时遵循“防粗心 ≠ 防内鬼”，绝不以零信任攻防假设反向催肥代码。
- **信任倒金字塔**：按确定性由高到低投入工程精力（确定性代码与架构 > 静态检查与测试 > 自动化验证 > 自然语言规范）；凡能下沉为 AST 守卫或契约测试的规则，优先代码化。

| 风险档位 | 适用范围 | 必过验证 |
| :--- | :--- | :--- |
| **Tier A（常规小改动）** | 文案、纯文档、单点修复、局部单测补充 | `python3 scripts/check.py` + 受影响定点单测 |
| **Tier B（高风险改动）** | `core/**`、`scripts/**`、`tests/arch/**`、`tests/test_scripts_gates.py`、`.github/workflows/**`、`skills/*/SKILL.md` | 红灯测试 → 最小实现 → `python3 scripts/check.py` → 对抗/属性验证 → 全量 `python3 scripts/verify.py`（写入 `verify-pass-tree` 印章） |

## 唯一标准命令入口

- **核心 CLI 入口**：`code-swarm-review <subcommand>`（通过 `pyproject.toml` 暴露 `core.cli:main`，支持 `--version`；本地开发亦兼容 `python3 -m core.cli <subcommand>`）
- **秒级内循环**：`python3 scripts/check.py`（支持 `--guards-only` / `--tests-only`；执行 `py_compile`、架构与 CLI/Skills 契约守卫、`test_scripts_gates`、`--wiki-only` 与全量 `unittest`）
- **全量验收与印章**：`python3 scripts/verify.py`（支持 `--json-out <path>`；校验工作区干净与 `HEAD^{tree}` 不变、以 `LC_ALL=C LANG=C python3 -W error` 跑全量含属性测试与文档零残留检查，并写入 `verify-pass-tree` 印章）
- **单文件测试速查**：`python3 -W error -m unittest tests.<module> -v`
- **本地 Hooks 与 Wiki**：
  - 安装双钩子：`python3 scripts/install_hooks.py`（配置 `core.hooksPath=scripts/git-hooks`）
  - 更新/校验 Wiki 索引：`python3 scripts/wiki_index.py --write` / `python3 scripts/wiki_index.py --check`
  - 文档零残留门禁：`python3 scripts/check_pr_docs.py`（纯方案分支显式传 `--allow-draft-rfc`）

## 不可编码红线

- **零外部运行时依赖**：`core/` 与 `scripts/` 严禁引入 Python 3.10+ 标准库以外的任何第三方包（`ARCH-001`）。
- **`gh` CLI 严格隔离**：除 `core/scm/github.py` 外，全仓代码、`skills/` 与 `references/` 严禁出现 `gh` 调用（`ARCH-004`）。
- **基线安全与 P0 红线**：审查时 `.csr/config.json`、`.csr/rules.md`、`.csr/noise-memory.json` 必须从 PR `base_sha` 读取，严禁信任 PR head；`P0` 缺陷永不抑制，且 PR 作者不可自消 `P0` 触发 `auto_approve`。
- **棘轮基线红线**：放宽 `tests/arch/ratchet-baseline.json`、架构守卫阈值或新增 `# noqa`/`# type: ignore` 逃生舱前，**必须先征得人工同意**；优先重构修复根因。
- **敏感与临时文件禁交**：严禁提交 `.env*`（放行 `.example`/`.sample`）、`.config.json`、`CLAUDE.md`、`*.pem`/`*.key`、`.csr/{worktrees,runs,feedback,reports}/`。
- **约定式提交**：`main` 分支采用 GitHub Squash-only merge（使用 `PR_TITLE` + `PR_BODY`），因此 PR 标题必须遵循约定式提交格式（`type(scope): summary`，type/scope 英文、摘要简洁清晰），由 `.github/workflows/pr-title.yml`（`PR Title Conventional Check`）强制校验；本地提交亦建议保持单一逻辑变更。

## 关键文档索引

- `docs/wiki/index.md`：项目唯一常青知识库目录（架构守卫、审查管线、收敛评分、反馈记忆与 CI 门禁）
- `docs/intranet-adapter-guide.md`：内网 Git 平台 `SCMAdapter` 二次开发与契约测试手册
- `skills/csr-swarm-review/SKILL.md`：Skill 1（图切片两阶段 PR 审查）执行契约
- `skills/csr-review-feedback-sync/SKILL.md`：Skill 2（每日合并 PR 反馈同步与记忆演化）执行契约
- `skills/csr-pr-comment-resolver/SKILL.md`：Skill 3（PR 检视意见半自动分诊、点赞/点踩、定向修复与标记已解决）执行契约
- `README.md`：安装配置、`.csr/config.json` 参数参考与定时任务集成指南
