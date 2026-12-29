---
title: 本地验证、双钩子与 CI 门禁
category: 工程与门禁
summary: check.py / verify.py 验证体系、verify-pass-tree 印章、确定性属性测试、双钩子与 3 分钟 CI 预算
---

# 本地验证、双钩子与 CI 门禁

## 1. 统一本地验证入口（纯 Python 3.10+ 标准库）

本仓所有工程脚本均位于 `scripts/`，零 Node/第三方依赖，遵循风险分级验证（Tier A 跑 `check.py` + 定点单测；Tier B 必过红灯 → 实现 → `check.py` → 对抗验证 → `verify.py`）：

- **秒级内循环 `python3 scripts/check.py`**（支持 `--guards-only` / `--tests-only`）：
  1. 全仓 `py_compile` 语法检查；
  2. 架构守卫（`tests/arch/test_architecture_guards.py`）、CLI/Skills 契约校验与门禁脚本自检（`tests/test_scripts_gates.py`）；
  3. Wiki 索引与格式体检（`scripts/check_pr_docs.py --wiki-only`）；
  4. 全量 `unittest` 套件。
- **全量验收与印章 `python3 scripts/verify.py`**（支持 `--json-out <path>` 输出结构化验收摘要供 CI 上传 artifact）：
  1. 核查起止工作区干净且 `HEAD^{tree}` 未发生变化；
  2. 执行 `check.py`；
  3. 在 `LC_ALL=C LANG=C python3 -W error` 严格环境下运行全量 `unittest`（含属性/对抗测试）；
  4. 执行 `scripts/check_pr_docs.py --head HEAD` 零残留门禁；
  5. 全部通过后写入当前树对象 SHA 至 `git rev-parse --git-path verify-pass-tree`。

## 2. 确定性属性与契约测试

除真实 Git 仓 E2E 与模块单测外，Layer 3 验证重点加固两类防线：

- **确定性属性/对抗测试（`tests/test_property_invariants.py`）**：基于固定种子 `random.Random(seed)` 运行 200+ 轮纯标准库随机对抗，覆盖 5 大核心不变量：(a) `slicer` 严格 `<= 10` 文件 / `<= 499` 行且变更行守恒；(b) `scoring` / `auto_approve` 单调性、`strictness 1–3` 与 `5/5` 充要性及 draft/`disputed_p0`/head 漂移/排除路径恒拒签；(c) `state` 分级异议（作者永不可自消 P0）与 Pass 2 严格子集；(d) `fingerprints` + `renderer` 含 Markdown/HTML 注入字符的往返无损解析；(e) `memory` 乱序/重复 `FeedbackRecord` 幂等与 `has_p0` 永不抑制。
- **文档与 Prompt 契约测试（`tests/test_cli_e2e.py`）**：同时校验 `README.md`、`SKILL.md` 与 `references/*.md` 中引用的 `code-swarm-review` 与 `python3 -m core.cli` 子命令、参数及顶层 `--version`/`--help` 与 `build_parser()` 一致、`.csr/config.json` 示例与 `core/config.py` 默认值一致，并将 3 个 Prompt 参考文档中的 JSON 示例送入核心解析器做真实反序列化校验。
- **打包与入口契约测试（`tests/test_packaging.py`）**：守卫 PEP 621 `pyproject.toml` 元数据（`version`、零运行时依赖 `dependencies = []`、仅打包 `core*` 与 `code-swarm-review = "core.cli:main"` 唯一 CLI 入口），并验证 `--version` 与 `main()` 入口行为。

## 3. 本地双钩子纪律

通过 `python3 scripts/install_hooks.py` 将仓库 `core.hooksPath` 指向 `scripts/git-hooks`：

- **`pre-commit`（秒级防线）**：
  - 拦截敏感、缓存与临时文件：`.env*`（放行 `.example`/`.sample`）、`.config.json`、`CLAUDE.md`、`__pycache__/`、`*.pyc`、`.csr/{worktrees,runs,feedback,reports}/`、`*.pem`/`*.key`。
  - 按暂存改动路径增量触发：`core/`、`skills/`、`README.md`、`tests/arch/` → `py_compile` + 架构与 CLI/Skills 契约守卫；`scripts/`、`.github/workflows/` → `test_scripts_gates.py`；`docs/` → `check_pr_docs.py --wiki-only`。
- **`pre-push`（PR 准入防线）**：
  - 校验文档零残留（`scripts/check_pr_docs.py`：特性分支允许 `--allow-draft-rfc`，推送 `main` 严禁放行）。
  - 触及高风险路径（`core/**`、`scripts/**`、`tests/arch/**`、`tests/test_scripts_gates.py`、`.github/workflows/**`、`skills/*/SKILL.md`）时强校验 `verify-pass-tree == local_sha^{tree}`（紧急逃生仅允许 `SKIP_VERIFY_GUARD=1`）。
  - 注：原分支粒度 Commit 卫生检查已由 GitHub Squash-only merge（`PR_TITLE` + `PR_BODY`）与独立 PR 标题工作流取代，`pre-push` 仅保留上述 `check_pr_docs.py` 与 `verify-pass-tree` 高风险印章守卫。

## 4. CI 工程约束与 LLM Wiki 零残留门禁

- **确定性 CI（`.github/workflows/ci.yml`）**：全部 Job 显式锁定 `runs-on: ubuntu-24.04` 与 **`timeout-minutes: 3`**，拆分为 4 个 Job：`architecture-and-skill-guards`（`ruff check` + `tests/arch`）、`docs-and-wiki`、`core-tests`（运行 `scripts/verify.py --json-out` 并上传验收 JSON artifact）与 `python-310-compat`；`pull_request` 不监听 `edited` 事件，避免修改 PR 标题/描述时取消或重跑全量 CI。
- **轻量 PR 标题门禁（`.github/workflows/pr-title.yml`）**：对应 `Protect main` Ruleset 必检状态名 **`PR Title Conventional Check`**，监听 `pull_request` 的 `opened`、`edited`、`reopened`、`synchronize`，锁定 `runs-on: ubuntu-24.04` 与 **`timeout-minutes: 3`**，零 checkout、零第三方 Action，通过 `env.PR_TITLE` 使用 Python 标准库正则校验约定式提交格式。
- **LLM Wiki 范式**：`docs/wiki/` 必须保持扁平单层、仅允许 `title`/`category`/`summary` 三键 frontmatter、禁建 `log.md`、禁写 `## 变更日志` / `## Changelog`；`docs/wiki/index.md` 仅由 `scripts/wiki_index.py --write` 自动生成并通过 `--check` 校验。合入主干前，`docs/superpowers/` 与 `docs/research/` 中的临时设计/计划稿必须完成 `ingest` 编译并清空删除。
