# code-swarm-review

图增强、两阶段强收敛 AI 代码审查双 Skill 系统，基于零外部运行时依赖的 Python 3.10+ 确定性核心（`core/`）、本地代码图谱能力（`codebase-memory-mcp`）以及面向 GitHub 与内网 Git 平台的可插拔 `SCMAdapter` 适配层构建。

> **语言约定**：本项目全部文档及由本系统驱动的 AI 代理问答、对话交互、PR 审查总结与缺陷说明，均**默认使用简体中文**（除非用户明确要求其他语言）；代码标识符、CLI 参数、JSON 字段名与机器协议枚举值保持原格式。

## 核心概览

- **`swarm-review`（Skill 1）**：在隔离的临时 `git worktree` 检出目录中审查 PR/MR（当本地 `HEAD != pr.head_sha` 或工作区不干净时自动隔离），结合 `codebase-memory-mcp` 图耦合边执行确定性切片（默认每片 `<= 15` 个文件、目标 `<= 499` 行且含 `50` 行尾部弹性，硬上限 `<= 549` 行；同步落盘紧凑单切片文件 `<run_dir>/slices/<slice_id>.json`），并行运行 Pass 1 高召回子代理输出 JSON 文件，再由 Pass 2 执行严格仅过滤的对抗证伪，计算确定性 `1–5` 置信度评分，发布带隐藏 HTML 收敛指纹的结构化 Markdown 审查评论，并在 `5/5` 且满足全部安全护栏时调用 `approve_pr`。
- **`pr-comment-resolver`（Skill 2）**：面向 PR 作者侧的检视意见处理 Skill，接受 PR ID 或 PR 链接，拉取未解决检视意见并由 AI 结合源码给出分诊建议：交互模式默认采用半自动人工确认门禁，无头编排器亦可通过显式阶段契约 `autonomous_triage=true` 启用全自主分诊并保留全部 fail-closed 安全红线；确认或审计后仅对 `down` 项发送显式文本驳回（`dismiss-comments`，不发送表情反应）、仅针对 `up` 意见修改代码并验证，最后将已修复的 `up` 线程标记为已解决（核心层 fail-closed 严禁误解决 `down` 意见）。
- **可插拔 SCM 适配层（`core/scm/`）**：内置 `GitHubAdapter`（基于 `gh` CLI），同时提供清晰的 `SCMAdapter` 抽象基类、平台能力降级矩阵以及可复用的内网 Git 平台契约测试套件。

## 系统架构

```text
+-----------------------------------+    +--------------------------------------+
|  Skill 1: swarm-review            |    |  Skill 2: pr-comment-resolver        |
|  - Pass 1 并行切片高召回           |    |  - fetch-comments / triage           |
|  - Pass 2 仅过滤对抗证伪           |    |  - dismiss-comments / resolve        |
+-----------------+-----------------+    +------------------+-------------------+
                  |                                         |
                  v                                         v
+--------------------------------------------------------------------------------------------+
|                        code-swarm-review  (Python 3.10+ 标准库 CLI)                        |
| preflight | slice | prepare-pass2 | validate-pass2 | publish | cleanup                     |
| fetch-comments | dismiss-comments | resolve-comments                                       |
+--------+-----------------------------------+-----------------------------------------------+
         |                                   |
         v                                   v
+------------------------+       +----------------------------------------------+
| codebase-memory-mcp    |       | SCMAdapter (core/scm/base.py)                |
| - index_repository     |       | - 内置: GitHubAdapter (`gh` CLI)              |
| - detect_changes       |       | - 插件: 通过配置加载 `module:ClassName`        |
| - trace_path / query   |       | - 能力声明与优雅降级                           |
+------------------------+       +----------------------------------------------+
```

## 前置依赖

- **Python 3.10+**（零第三方运行时依赖，仅使用 Python 标准库）
- **`uv`**（或 `pipx`，用于以独立虚拟环境全局安装 `code-swarm-review` CLI）与 **Node.js（`npx`）**（用于推荐的两步方式安装两个 Agent Skills）
- **`git`**（需支持 `git worktree`）
- **`gh` CLI**（已完成登录认证，仅内置 GitHub SCM 适配器需要；内网团队可替换为自定义 `SCMAdapter` 插件）
- **`codebase-memory-mcp`**（已在 Agent 宿主中配置，用于本地代码图谱索引与多跳调用链追踪）

## 安装配置

两个 Skill 的定义分别位于 `skills/csr-swarm-review` 与 `skills/csr-pr-comment-resolver`（`.agents/` 已加入 `.gitignore`，避免本机软链接进入版本控制）。

### 推荐安装（两步）

```bash
# 1. 全局隔离安装零依赖 Python CLI（也可用 pipx install git+https://github.com/we-happy-do/code-swarm-review.git）
uv tool install git+https://github.com/we-happy-do/code-swarm-review.git
code-swarm-review --version

# 2. 安装两个 Agent Skills
npx skills add we-happy-do/code-swarm-review
```

### 为何推荐独立虚拟环境隔离

`uv tool` / `pipx` 会为 `code-swarm-review` 创建独立隔离的虚拟环境，仅将 `code-swarm-review` 可执行入口暴露到 `PATH`，从而确保本项目的顶层包目录 `core/` 不会与目标业务项目的虚拟环境或同名包产生命名冲突与依赖污染。

### 升级方式

```bash
# 升级全局 CLI
uv tool upgrade code-swarm-review

# 升级两个 Agent Skills
npx skills update
```

### 本地开发与贡献者安装

如需在本地修改源码并实时生效，可克隆仓库后以可编辑模式安装 CLI：

```bash
git clone https://github.com/we-happy-do/code-swarm-review.git ~/code/code-swarm-review
cd ~/code/code-swarm-review
uv tool install -e .
# 或在开发虚拟环境中执行：pip install -e .
```

如需兼容旧版纯软链接方式（不安装 CLI 入口），可将两个 Skill 软链接至 `~/.agents/skills/`（或目标仓库已忽略的 `.agents/skills/`），并继续通过 `PYTHONPATH` 调用 `python3 -m core.cli`：

```bash
mkdir -p ~/.agents/skills
ln -s ~/code/code-swarm-review/skills/csr-swarm-review ~/.agents/skills/csr-swarm-review
ln -s ~/code/code-swarm-review/skills/csr-pr-comment-resolver ~/.agents/skills/csr-pr-comment-resolver

# 开发回退调用方式
PYTHONPATH=~/code/code-swarm-review python3 -m core.cli <subcommand>
```

## 被审查仓库配置（`.csr/`）

需要提交到被审查仓库中的持久化文件（在 `swarm-review` 执行期间**始终从 PR 的 base 分支读取**，防止 PR 通过修改 `.csr/` 削弱自身审查或自动批准策略）：

- `.csr/config.json`：SCM 适配器配置、自动批准策略、切片参数、忽略规则、并发度及可选的 Pass 2 模型覆写。
- `.csr/rules.md`：团队人工编写与维护的审查规范。

需加入 `.gitignore` 的临时运行目录：

```gitignore
.csr/worktrees/
.csr/runs/
.csr/feedback/
.csr/reports/
```

### `.csr/config.json` 参数参考

```json
{
  "scm": {
    "provider": "github",
    "plugin_module": null,
    "options": {}
  },
  "auto_approve": {
    "enabled": true,
    "max_risk": "CRITICAL",
    "exclude_paths": []
  },
  "slicer": {
    "max_files": 15,
    "max_lines": 499,
    "tail_slack_lines": 50
  },
  "ignore_patterns": [
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.lock",
    "*.generated.*",
    "*.pb.go",
    "vendor/**",
    "node_modules/**",
    "dist/**",
    "build/**"
  ],
  "strictness": 2,
  "pass2_model": null,
  "max_concurrency": 4,
  "constitution_files": [
    "AGENTS.md"
  ],
  "constitution_max_chars": 12000,
  "auto_resolve_addressed": false
}
```

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `scm.provider` | `"github"` | 已注册的 SCM 平台提供方名称 |
| `scm.plugin_module` | `null` | 可选外部 `SCMAdapter` 插件路径，格式为 `package.module:ClassName` |
| `scm.options` | `{}` | 透传给 `cls(repo_root=..., options=...)` 的适配器专属参数 |
| `auto_approve.enabled` | `true` | 设为 `false` 时切换为仅评论模式（永不自动批准） |
| `auto_approve.max_risk` | `"CRITICAL"` | 允许自动批准的最高图风险等级（`LOW`、`MEDIUM`、`HIGH`、`CRITICAL`） |
| `auto_approve.exclude_paths` | `[]` | 命中这些 glob 路径（含重命名旧/新路径）时，即便 `5/5` 也不自动批准 |
| `slicer.max_files` | `15` | 单个切片允许的最大文件数（正整数） |
| `slicer.max_lines` | `499` | 单个切片的目标最大变更行数（正整数，仅计 `+`/`-` 行） |
| `slicer.tail_slack_lines` | `50` | 尾部弹性缓冲行数（非负整数；允许吸收微尾块避免碎块切片，硬天花板为 `max_lines + tail_slack_lines`；设为 `0` 时严格不超过 `max_lines`） |
| `ignore_patterns` | *（见上）* | 切片时排除的 POSIX glob 路径规则 |
| `strictness` | `2` | 审查严格度（`1` = 详细模式，`in_diff` `P2` 阻塞合并并发布行内评论；`2` = 平衡默认，`P0`–`P1` 阻塞合并，`in_diff` `P2` 发布非阻塞行内评论；`3` = 仅关键问题，确定性抑制全部 `P2`） |
| `pass2_model` | `null` | 可选的 Pass 2 对抗验证模型提示（用于模型反转） |
| `max_concurrency` | `4` | Pass 1 切片子代理的最大并发数 |
| `constitution_files` | `["AGENTS.md"]` | 从 PR `base_sha` 额外读取的正向仓库宪法文件列表（与 `.csr/rules.md` 人工规则合并喂给 Pass 1；设为 `[]` 可禁用） |
| `constitution_max_chars` | `12000` | 正向仓库宪法拼接后的字符预算上限（超出时确定性截断，防止污染 Pass 1 上下文） |
| `auto_resolve_addressed` | `false` | 设为 `true` 且平台支持线程操作时，`publish` 会自动 resolve 已由 Pass 2 验证为 `addressed` 的本系统行内线程 |

## 运行 Skill 1：`swarm-review`

直接向你的 AI 代理下达指令，对指定 PR 执行 `swarm-review`（例如审查 `/path/to/repo` 中的 PR `128`）。该 Skill 在底层依次执行以下步骤：

1. `code-swarm-review preflight --pr <pr-ref> --repo-root <repo-root>`（`--full` 强制全量 diff；`--keep-worktree` 保留临时检出目录）
2. 调用 `codebase-memory-mcp` 建立图索引并执行 `detect_changes` / `trace_path` / `query_graph` / `get_file_outline`
3. `code-swarm-review slice --diff-file ... --out ... --graph-edges ... --outlines ... --repo-root ... --base-sha ...`
4. 并行调度 Pass 1 子代理，写入 `<run_dir>/pass1/<slice_id>.json`
5. `code-swarm-review prepare-pass2 --pass1-dir ... --out ...`（按 `(file, line_overlap)` 确定性预聚类跨切片重复候选）
6. 运行 Pass 2 仅过滤对抗证伪，写入 `<run_dir>/pass2/verdicts.json`
7. `code-swarm-review validate-pass2 --preflight ... --pass1-dir ... --verdicts ... --clusters ... --risk-level ... --out ...`
8. `code-swarm-review publish --preflight ... --final ... --summary-text ... [--mermaid-file ...] --out ...`
9. `code-swarm-review cleanup --preflight ...` + 调用 `codebase-memory-mcp` 的 `delete_project` 清理临时图索引

完整的执行契约、评分规则与分级异议权限（PR 作者不可自消 `P0`）详见 [`skills/csr-swarm-review/SKILL.md`](skills/csr-swarm-review/SKILL.md)。

## 运行 Skill 2：`pr-comment-resolver`

向 AI 代理提供 PR ID 或 PR 链接（例如处理 `/path/to/repo` 中的 PR `42` 检视意见），该 Skill 按半自动分诊四步流执行：

1. `code-swarm-review fetch-comments --pr <pr-ref> --repo-root <repo-root>` 拉取未解决检视意见到 `<run_dir>/comments.json`
2. AI 读码评估并输出中文分诊表，等待人工确认或微调每条意见的 `up`（采纳修改）/ `down`（不改驳回）后写出 `<run_dir>/triage.json`
3. 若存在 `vote == "down"` 驳回项，执行 `code-swarm-review dismiss-comments --comments <run_dir>/comments.json --decisions <run_dir>/triage.json --repo-root <repo-root>` 仅对 `down` 项发送显式文本驳回回复（不发送表情反应，也不对 `up` 项刷冗余回复）
4. 仅针对 `vote == "up"` 的意见修改代码并运行测试验证，向用户确认提交/推送后，调用 `code-swarm-review resolve-comments --comments <run_dir>/comments.json --decisions <run_dir>/triage.json --resolutions <run_dir>/resolutions.json --repo-root <repo-root>` 将已修复的 `up` 线程标记为已解决

若由上游无头编排器在阶段契约中显式声明 `autonomous_triage=true`，Skill 2 可切换为无头全自主模式：跳过 Step 2 人工确认暂停，先产出中文审计报告 `triage-report-r<N>.md`（或编排器指定路径）与 `triage.json`，再仅对 `down` 项执行 `dismiss-comments`、仅修复 `vote == "up"` 项、运行验证并写出 `resolutions.json`；无头模式下严禁执行 `git commit` / `git push`，支持编排器在推送后统一调用 `resolve-comments`（如 `csr_post_push_resolve` 移交），且仍严格守住安全红线——遇到无法自证消解的 `P0` 误报争议或真实需求歧义时立即停手并升级返回 `needs_human`。

完整的执行契约、双模式分诊门禁与 fail-closed 护栏详见 [`skills/csr-pr-comment-resolver/SKILL.md`](skills/csr-pr-comment-resolver/SKILL.md)。

## 运行测试

```bash
# 秒级本地内循环（语法检查、架构与契约守卫、Wiki 检查、全量单测）
python3 scripts/check.py

# 全量严格验收（严格告警模式、属性对抗测试、零残留门禁并写入 verify-pass-tree 印章）
python3 scripts/verify.py
```

如需不通过包装脚本直接定点运行测试：`python3 -W error -m unittest discover -s tests -v`。

## 文档与内网集成

- 项目常青知识库目录：[`docs/wiki/index.md`](docs/wiki/index.md)
- 工程规范与架构分层地图：[`AGENTS.md`](AGENTS.md)
- 内网 SCM 适配器开发指南：[`docs/intranet-adapter-guide.md`](docs/intranet-adapter-guide.md)
