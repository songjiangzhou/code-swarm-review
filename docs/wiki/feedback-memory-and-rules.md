---
title: 跨 PR 反馈记忆与自动规则演化
category: 反馈与记忆
summary: Skill 2 每日同步流、防 squash/rebase 污染采纳判定、幂等计数、P0 永不抑制与 auto-rules 保护
---

# 跨 PR 反馈记忆与自动规则演化

## 1. 每日三步同步流与本地写入边界

`review-feedback-sync`（Skill 2）面向外部定时任务（如每日 Cron）设计，采用严格三步流：

1. **Harvest（`code-swarm-review sync-fetch`，本地开发兼容 `python3 -m core.cli`）**：按目标分支与日期窗口（`--target-branch`、`--date`、`--tz-offset`）拉取已合并 PR 及其 `<!-- csr:finding ... -->` 评论、线程、反应、解决状态与人类回复，写入 `.csr/feedback/<YYYY-MM-DD>-<safe_branch>.json`（分支名中的 `/`、`\` 规范化为 `__`）。
2. **Classify（`references/classify-feedback.md`）**：由代理将每条收获发现分类为 `FeedbackRecord` 列表并写入 `<classified.json>`，原样保留 `pr_id`、`finding_id`、`fp` 与 `severity`（严禁将 `P0` 降级）。
3. **Update Memory & Digest（`code-swarm-review memory-update`）**：幂等更新 `.csr/noise-memory.json` 与 `.csr/rules.md` 自动区块，并生成日报 `.csr/reports/<YYYY-MM-DD>-<safe_branch>.md` 与约定式提交说明 `.csr/reports/<YYYY-MM-DD>-<safe_branch>.commit-msg.txt`。

- **仅本地写入原则**：Skill 2 v1 绝不在内部执行 `git push` 或创建 PR，所有 Git 认证、分支保护与提交推送交由外层 Cron 包装脚本消费 `.commit-msg.txt` 完成。

## 2. 防 Squash / Rebase 污染的采纳证据

在 squash merge 或 rebase merge 工作流中，直接对比 `reviewed_commit..merge_commit_sha` 会混入目标分支上其他无关提交，导致采纳率严重失真。`sync-fetch` 与 `core/memory.py:compute_adoption_evidence` 强制执行以下策略：

- **首选精确区间**：仅使用 `adapter.get_pr_diff(pr_ref, base_sha=reviewed_commit, head_sha=pr.head_sha)` 对比审查提交到 PR 最终 head 之间的作者改动。
- **Force-Push 安全回退**：若 `reviewed_commit` 因强制推送或变基不可达，自动回退到完整 PR diff（标记 `diff_fallback: true`），截取目标文件 `[start_line - 3, end_line + 3]` 窗口内重叠的 hunk 片段（上限 40 行）交由 Classify 代理结合原始缺陷描述判定。

## 3. 分类口径、幂等性与抑制阈值

### 四类合法分类结果

- `ADOPTED`：代码按建议修复，或获得 `👍` / 正向确认回复。
- `DISMISSED_EXPLICIT`：`👎` 反应或人类显式拒绝理由（如 `"by design"`、`"won't fix"`）。
- `DISPUTED_FALSE_POSITIVE`：人类指出审查存在事实性错误。
- `IGNORED_IMPLICIT`：PR 合并时既未修改对应代码行，也无显式回复。

### 幂等键与收敛规则

- **严格幂等**：`update_noise_memory` 以 `f"{pr_id}:{finding_id}"` 为键记录在 `memory.processed_findings` 中；同一日期重复运行或乱序重放 `FeedbackRecord` 绝不重复计数。
- **非 `P0` 抑制与自动恢复**（阈值取自 `.csr/config.json` 的 `memory` 配置）：
  - 当 `dismissed + thumbs_down >= dismiss_threshold`（默认 `3`），或 `ignored >= ignore_threshold`（默认 `5`）且 `adopted == 0` 时，模式晋升为 `status: "suppressed"`。
  - 若后续 `adopted > dismissed + thumbs_down`，已抑制的非 `P0` 模式自动恢复为 `status: "active"`。

## 4. P0 永不抑制护栏与 `auto-rules` 区块保护

- **P0 永不抑制（P0 Never-Suppress Guard）**：凡携带 `severity == "P0"` 或已标记 `has_p0 == True` 的模式，**无论异议或忽略次数多高，永远保持 `status: "active"`**，绝不晋升为 `suppressed`。针对 `P0` 的 `DISPUTED_FALSE_POSITIVE` 会写入 `memory.false_positive_calibration`，指导 Pass 2 重点核查上游守卫，而非静默安全/数据丢失/崩溃类缺陷检测。
- **人类规则零破坏**：`sync_auto_rules_md` 仅重写 `.csr/rules.md` 中 `<!-- csr:auto-rules:start -->` 与 `<!-- csr:auto-rules:end -->` 之间的内容；若文件中尚未存在这两个标记，则在文件末尾追加该区块，绝不修改任何人工编写的团队规范。
