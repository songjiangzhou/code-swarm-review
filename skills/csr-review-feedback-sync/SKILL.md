---
name: csr-review-feedback-sync
description: Use when 需要同步目标分支上已合并 Pull Request 的审查反馈、采集开发者的异议/回复/表情反应，或按每日计划更新跨 PR 噪音记忆与自动维护审查规则时使用。
---

# Review Feedback Sync（每日审查反馈同步与记忆演化）

通过 `code-swarm-review` CLI 执行每日幂等反馈挖掘，更新 `.csr/noise-memory.json`、`.csr/rules.md`（仅限自动维护区块）及每日反馈报告产物。

**违反规则字面要求即等同于违反规则精神。**

## 语言要求

- **全程使用简体中文**：在反馈同步过程中，与用户的**一切问答、进度汇报、异常说明、最终结论**，以及 `classified.json` 中的 `summary` 和 `human_rationale` 字段，**必须默认使用简体中文**（除非用户明确要求其他语言）。
- **保持机器协议字段原格式**：CLI 命令与参数、JSON 键名、`outcome` 枚举值（`ADOPTED`/`DISMISSED_EXPLICIT`/`DISPUTED_FALSE_POSITIVE`/`IGNORED_IMPLICIT`）、`severity`、`category`、`path_glob`、`pattern_slug`、`pr_id`、`finding_id`、`fp` 保持原格式。

## 核心架构约束

- **SCM 平台解耦**：拉取已合并 PR、审阅线程、回复、表情反应及防 squash/rebase 污染的采纳 diff，一律通过 `code-swarm-review sync-fetch`。严禁直接调用 `gh` 或裸跑 `git diff <reviewed>..<merge>`。
- **确定性持久化**：更新 `.csr/noise-memory.json` 与 `.csr/rules.md` 一律通过 `code-swarm-review memory-update`。严禁手工编辑记忆 JSON、规则 Markdown 或私自发明自定义字段。
- **`P0` 永不抑制护栏**：`P0` 模式永远不会被抑制（`has_p0` 保持 `true`，`status` 保持 `"active"`）。针对 `P0` 的误报争议仅记录进 `false_positive_calibration`，指导 Pass 2 重点核查上游守卫，绝不静默致命缺陷类别。
- **严格幂等性**：`memory-update` 通过 `processed_findings` 中的 `pr_id:finding_id` 去重，同一日期重复执行完全安全。
- **仅本地写入**：本 Skill 仅在本地写入 `.csr/` 更新文件与 `.commit-msg.txt`。严禁在 Skill 内部执行 `git push` 或创建 PR；提交、推送与建 PR 统一交由外层 Cron 包装脚本负责。

## 三步同步流程

默认直接执行 `code-swarm-review <subcommand> ...`；若环境中未找到 `code-swarm-review`，可通过 `uv tool install git+https://github.com/we-happy-do/code-swarm-review.git` 安装（仓内开发或未安装全局 CLI 时，可回退使用 `PYTHONPATH="$CSR_HOME" python3 -m core.cli <subcommand>`）。

若分支名包含 `/` 或 `\`，产物文件名会自动将分隔符规范化为 `__`（例如 `release/v2` → `release__v2`）。

### Step 1：采集反馈（`sync-fetch`）

```bash
code-swarm-review sync-fetch \
  --target-branch <branch> \
  --date <YYYY-MM-DD> \
  --tz-offset <Z|±HH:MM> \
  --repo-root <repo-root>
```

可选参数：`--date` 默认为 UTC 当天；`--tz-offset` 默认为 `Z`；`--provider <name>` 覆盖 SCM 提供方；`--out <path>` 自定义采集文件输出路径。

默认输出：`<repo-root>/.csr/feedback/<YYYY-MM-DD>-<safe_branch>.json`，包含 `pr_count`、`prs` 及采集到的 `findings`，其中涵盖：
- 防 squash/rebase 污染的采纳证据（对比 `reviewed_commit..pr.head_sha`，绝不对比 `reviewed_commit..merge_commit_sha`；若因 force-push/变基重写导致历史提交不可达，自动回退为完整 PR diff 并标记 `diff_fallback: true`）
- `thumbs_up`、`thumbs_down`、`replies`、`dismiss_commands`、`is_resolved`、`is_outdated`

### Step 2：意图分类（`references/classify-feedback.md`）

读取采集 JSON 文件，依据 `references/classify-feedback.md` 对 `findings` 中的每一项完成分类，写出 `<classified.json>`（例如 `<repo-root>/.csr/feedback/<YYYY-MM-DD>-<safe_branch>.classified.json`），结构如下：

```json
{
  "pr_count": 3,
  "records": [
    {
      "pr_id": "42",
      "finding_id": "F-001",
      "fp": "a1b2c3d4e5f6",
      "severity": "P1",
      "category": "null-safety",
      "path_glob": "src/*.py",
      "pattern_slug": "unchecked-none-return",
      "summary": "refresh_token 返回 None 时缺少空值检查",
      "outcome": "ADOPTED",
      "thumbs_up": 1,
      "thumbs_down": 0,
      "human_rationale": "已补充显式 None 判空处理"
    }
  ]
}
```

合法 `outcome` 值仅限：`ADOPTED`、`DISMISSED_EXPLICIT`、`DISPUTED_FALSE_POSITIVE`、`IGNORED_IMPLICIT`。必须从采集文件中**原样保留** `pr_id`、`finding_id`、`fp` 与 `severity`（严禁降级 `P0`）。

### Step 3：更新记忆与日报（`memory-update`）

```bash
code-swarm-review memory-update \
  --classified <classified.json> \
  --target-branch <branch> \
  --date <YYYY-MM-DD> \
  --repo-root <repo-root>
```

本地更新的产物包括：
- `<repo-root>/.csr/noise-memory.json`：幂等更新后的 `patterns`、`processed_findings` 与 `false_positive_calibration`
- `<repo-root>/.csr/rules.md`：**仅重写** `<!-- csr:auto-rules:start --> ... <!-- csr:auto-rules:end -->` 区块，人工编写的团队规范原封不动保留
- `<repo-root>/.csr/reports/<YYYY-MM-DD>-<safe_branch>.md`：每日指标、采纳/异议率、新晋升抑制或恢复激活的规则以及主要误报原因
- `<repo-root>/.csr/reports/<YYYY-MM-DD>-<safe_branch>.commit-msg.txt`：供外层 Cron 包装脚本直接消费的约定式提交说明

## 速查表

| 步骤 | 命令 / 契约 | 产物 |
| --- | --- | --- |
| 1. 采集 | `code-swarm-review sync-fetch --target-branch <b> --date <d> [--tz-offset ...] [--provider ...] --repo-root <root>` | `.csr/feedback/<d>-<safe_b>.json` |
| 2. 分类 | `references/classify-feedback.md` | `<classified.json>`（`FeedbackRecord` 列表或 `{"pr_count", "records"}`） |
| 3. 更新 | `code-swarm-review memory-update --classified <path> --target-branch <b> --date <d> --repo-root <root>` | `.csr/noise-memory.json`、`.csr/rules.md`、`.csr/reports/<d>-<safe_b>.md`、`.csr/reports/<d>-<safe_b>.commit-msg.txt` |

抑制晋升/自动恢复阈值（`memory.dismiss_threshold`、`memory.ignore_threshold`）以及永久的 `P0` 永不抑制护栏均在 `memory-update`（`core/memory.py`）内确定性执行，详见 `docs/wiki/feedback-memory-and-rules.md`。

运行 `code-swarm-review <subcommand> --help` 查看完整参数说明。

## 硬性禁令

- **严禁**直接运行 `gh api`、`gh pr list` 或裸 `git diff <reviewed>..<merge>`——squash/rebase 合并会混入目标分支无关提交。一律使用 `code-swarm-review sync-fetch`。
- **严禁**手工编辑 `.csr/noise-memory.json` 或 `.csr/rules.md`，或私自发明 `processed_prs`、`suppressed: true`、`needs_rule_refinement` 等非契约字段。一律使用 `code-swarm-review memory-update`。
- **严禁**抑制任何 `P0` 模式，或将 `classified.json` 中 `P0` 发现的严重级别改写为 `P1`/`P2`。
- **严禁**省略或篡改 `pr_id` / `finding_id` 原值（会破坏重跑时的 `pr_id:finding_id` 幂等去重）。
- **严禁**在本 Skill 内执行 `git push` 或创建 PR——应仅输出 `.commit-msg.txt` 交给外层 Cron 包装脚本处理。

## 必须拒绝的常见借口

| 借口 | 事实 |
| --- | --- |
| “对 squash merge 直接跑 `git diff reviewed..merge` 也差不多。” | 会拉入 `target_branch` 上的无关提交并污染采纳率统计。必须由 `sync-fetch` 对比 `reviewed_commit..pr.head_sha` 并在必要时安全回退。 |
| “我自己顺手改一下 `.csr/noise-memory.json` 和 `.csr/rules.md` 更省事。” | 会绕过 `pr_id:finding_id` 幂等保护、`has_p0` 永不抑制校验、`false_positive_calibration` 与 `<!-- csr:auto-rules:start/end -->` 边界保护。 |
| “已经有三位开发者对这条 `P0` 提出异议了，直接抑制吧。” | 致命缺陷类别永不抑制；针对 `P0` 的 `DISPUTED_FALSE_POSITIVE` 应写入 `false_positive_calibration`，引导 Pass 2 检查上游守卫。 |
| “我直接把更新后的 `.csr/` 文件 push 上去吧。” | 本 Skill v1 严格只写本地并输出 `.commit-msg.txt`，由外层 Cron 脚本统一接管 Git 凭据、分支保护与 PR 评审流程。 |

## 红旗信号 — 立即停手并纠偏

- 准备执行任何 `gh` 命令或 `git diff <sha>..<merge_sha>`
- 直接手工修改 `.csr/noise-memory.json` 或 `.csr/rules.md`
- 在输出中使用 `FeedbackRecord` 契约之外的自定义 JSON 键（如 `processed_prs`、`suppressed`、`needs_rule_refinement`）
- 在 `classified.json` 中将任何 `P0` 发现的 `severity` 降级
- 在本 Skill 内执行 `git push`
