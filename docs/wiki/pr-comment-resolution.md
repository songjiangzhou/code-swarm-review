---
title: PR 检视意见分诊、表态与定向修复
category: 审查管线
summary: Skill 3（pr-comment-resolver）半自动分诊与无头全自主模式（autonomous_triage=true）、SCM 写回契约、fail-closed 护栏与内网能力降级
---

# PR 检视意见分诊、表态与定向修复

## 1. 定位与双模式分诊原则

`pr-comment-resolver`（Skill 3，契约见 [`skills/csr-pr-comment-resolver/SKILL.md`](../../skills/csr-pr-comment-resolver/SKILL.md)）补齐 PR 作者侧闭环：针对给定 PR ID 或 PR 链接，完成「拉取未解决检视意见 → AI 读码评估（默认人工确认 / 无头 `autonomous_triage=true` 全自主审计）→ 回写 👍/👎 → 仅修复 👍 项并验证 → 标记已修复线程为已解决」。

- **半自动分诊（默认交互模式，人工确认门禁）**：AI 必须先结合源码上下文给出逐条「建议 👍 修改 / 建议 👎 不改」及评估理由，等待用户确认或微调后再执行任何远程表态或源码修改，避免误点踩真实缺陷或误改架构代码；交互式口头催促不得跳过该门禁。
- **无头全自主模式（`autonomous_triage=true`）**：仅当上游无头编排器（如 `software-factory`）在阶段契约中显式声明 `autonomous_triage=true` 时触发（交互模式仍保持半自动）。激活后跳过 Step 2 人工交互暂停，先输出中文审计报告（`triage-report-r<N>.md` 或编排器指定路径）与 `triage.json`，再依次执行 `apply-reactions`、仅修改 `vote == "up"` 项并通过验证后写出 `resolutions.json`；无头模式下严禁执行 `git commit` / `git push`，若编排器启用推送后统一解决（如 `csr_post_push_resolve`），则移交产物路径供其推送后调用 `resolve-comments`。全过程严格保留全部安全红线：`P0` 不可由 PR 作者自消、`vote == "down"` 严禁改码或写入 `resolutions.json`，遇到真实需求歧义或无法自证消解的 `P0` 误报争议时立即停手并升级返回 `needs_human`。
- **默认不擅自推送**：修改并完成受影响测试验证后，向用户汇报 `git diff` 摘要与验证证据，经确认后再执行提交或推送。
- **与 `swarm-review` / `review-feedback-sync` 协同**：对 `swarm-review` 产生的 `P1` 意见点踩时可附带 `reply_body`（或 `dismiss <ID>: <reason>`），确保后续复审与每日反馈同步准确识别；`P0` 意见仍受服务端分级异议规则约束，作者不可自消。

## 2. 确定性核心与 CLI 子命令

为守住 L0–L4 单向分层与棘轮行数基线，能力拆分为以下模块：

- **L0 `core/scm/base.py`**：在 `SCMAdapter` 新增 3 个向后兼容的非抽象默认写回方法（默认抛 `SCMError`），零 Fork 内网插件无需破坏性改动：
  - `add_comment_reaction(pr_ref, comment_id, reaction, *, is_review_comment=True)`
  - `reply_review_thread(pr_ref, thread_id, body)`
  - `resolve_review_thread(pr_ref, thread_id)`
- **L3 `core/scm/github_queries.py` + `core/scm/github.py`**：将纯 GraphQL 查询/变更文档与正则/解析工具拆至 `github_queries.py`（零 `gh` 与 `subprocess`），由 `GitHubAdapter` 统一通过 `gh` 执行：
  - `add_comment_reaction` 双轨路由：纯数字 REST 评论 ID 走 `pulls/comments/{id}/reactions` 或 `issues/comments/{id}/reactions`，GraphQL Node ID（如 `PRRC_...`）走 `addReaction` mutation，且所有写回均经 `_extract_pr_number` 校验防跨仓库 PR URL 误操作。
  - `reply_review_thread` 走 `addPullRequestReviewThreadReply` mutation；`resolve_review_thread` 走 `resolveReviewThread` mutation 并强校验返回 `isResolved is True`。
- **L2 `core/review_comments.py`**：纯离线确定性引擎，负责 `normalize_vote`、`extract_review_items`、`validate_triage_decisions`（强制绑定权威 `thread_id`/`comment_id`，防止伪造 ID）与 `validate_resolution_targets`。
- **L4 `core/resolve_ops.py`**：通过 `code-swarm-review`（`core/cli.py`，本地开发兼容 `python3 -m core.cli`）注册 3 个子命令：
  1. `fetch-comments`：拉取未解决线程（及无线程对应的顶层折叠 CSR 发现），默认落盘 `.csr/runs/pr-<pr_key>/comments/comments.json`；支持 `--include-resolved`、`--csr-only`。
  2. `apply-reactions`：按确认后的 `triage.json` 回写 `+1`/`-1` 表情及可选 `reply_body`，产出 `reactions.json`。
  3. `resolve-comments`：对照 `comments.json`、`triage.json` 与 `resolutions.json` 标记已修复线程为已解决，产出 `resolve-result.json`。

## 3. Fail-Closed 护栏、幂等性与能力降级

- **点踩与未表态硬拦截（Fail-Closed）**：`validate_resolution_targets` 与 `resolve-comments` 强制校验所有待解决条目在 `triage.json` 中必须为 `vote == "up"` 且存在于 `comments.json`。一旦混入 `down`、未表态或未知 `item_id`，CLI 在执行任何远程 API 写操作前直接报错退出（零副作用）。该不变量同时由 `tests/test_property_invariants.py` 随机化属性测试守护。
- **已解决线程幂等跳过**：若目标 `up` 条目在 `comments.json` 中已标记 `is_resolved: true`，`resolve-comments` 将其归入 `skipped_already_resolved` 并正常返回 0，不重复写远端。
- **内网平台能力降级**：
  - `supports_reactions=False`：`apply-reactions` 自动降级为线程回复（或顶层 PR 评论）记录 `[👍 采纳]`/`[👎 不采纳]`，计入 `degraded_count`。
  - `supports_thread_resolution=False`：`resolve-comments` 自动降级为线程回复（或顶层 PR 评论）注明已修复解决，计入 `degraded_count`。
  - `supports_inline_comments=False`：`fetch-comments` 仍可提取顶层折叠 `<!-- csr:finding ... -->` 项，写回与解决统一降级走 `post_pr_comment`。
