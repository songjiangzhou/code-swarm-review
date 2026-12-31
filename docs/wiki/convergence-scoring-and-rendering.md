---
title: 收敛机制、确定性评分与渲染降级
category: 收敛与门禁
summary: 增量范围锁、分级异议权限、strictness 1–3 与 1–5 确定性评分、auto_approve 护栏及结构化降级渲染
---

# 收敛机制、确定性评分与渲染降级

## 1. 跨轮增量范围锁与收敛保障

为避免“修复旧问题后又在未改动代码上冒出新 nit”的不收敛死循环，第 2 轮及以上复审遵循三项铁律：

- **增量范围锁（Incremental Scope Lock）**：`preflight` 默认进入 `INCREMENTAL` 模式，仅对 `last_reviewed_commit..head_sha`（含同基线 `amend`/`fixup`/`rebase -i` 强推经 `compute_same_base_tree_diff` 计算的两点树直比，真正换基到新主干或历史不可达时才安全回退 `FULL`）及其图邻域切片（除非显式传入 `--full`）。存量未改动且未被本轮破坏的文件/符号对新 `P1`/`P2` 上锁，候选项一律以 `out_of_incremental_scope` 拒绝，严禁在未改动代码上留 `[nit]` 或“可选后续优化”。仅经证实的 `P0`，以及**因本轮增量契约变更导致直接调用方/被调方新破损且已标明 `trigger_source_symbol` 的 `P1` `outside_diff`** 可打破范围锁。
- **无噪音线程更新与可选自动收口**：第 2 轮起只更新顶层 PR Summary（将已修复项迁入 `已解决：X/Y`），不在历史行内线程上追加机器人回复；当仓库显式启用 `auto_resolve_addressed: true` 且平台支持时，`publish` 会对已验证 `addressed` 的本系统行内线程执行 best-effort 自动 resolve。
- **严格子集、同类位置合并与去重**：Pass 2 经 `validate-pass2` 校验后，输出严格为 Pass 1 候选子集；`duplicate + merged_into` 兄弟点位自动合并至主发现的 `related_locations` 并持久化到 `<!-- csr:finding ... -->` 标签，与历史未关闭项（`duplicate`）及已授权异议指纹（`already_dismissed`）确定性去重。
- **高轮次启发式边界校准与局部震荡提醒**：在 `INCREMENTAL` 第 2 轮起，正则、文本脱敏、白名单等启发式规则在核心契约已满足时，仅由极端人工自然语言对抗组合触发的边角按 `P2` 处理并建议确定性替代方案（默认 `strictness=2` 下 `P2` 非阻塞，`strictness=1` 沿用 `in_diff` `P2` 阻塞规则；真实泄露与主路径回归照常定级）。`publish` 调用 `core/scoring.py:detect_local_oscillation_warnings` 对比相邻轮次状态：仅当上一轮开放阻塞 `A` 本轮转为 `addressed`、且同一规范化 `(file, category)` 在本轮新开不同指纹的非 `P0` 阻塞 `B` 时，向现有 PR 总结 `warnings` 追加人工裁决提醒，不改动 `final.json`、评分或 `P0` 保护。

## 2. 分级线上异议权限

`core/state.py` 在 `preflight` 同步评论、线程与表情反应时，按严重级别强制执行分级异议权威：

| 级别 | 有效异议方式 | 权限与状态流转 |
| :--- | :--- | :--- |
| **`P2`** | `👎`、显式 `dismiss <ID>: <reason>` 或静默 resolve 线程 | PR 作者或任意审阅者均可异议 → 状态转 `dismissed` 并移出未解决集（普通回复如 `"Fixed in <sha>"` 不算异议） |
| **`P1`** | 显式 `dismiss <ID>: <reason>`，或**同一操作者**的 `👎` + 非空拒绝理由回复 | PR 作者或任意审阅者可异议；静默 resolve 或仅回复 `"Fixed in <sha>"` 保持 `still_open`，交由 Pass 2 复核代码修复 |
| **`P0`** | 仅**非作者审阅者**的显式异议，或代码修复并经 Pass 2 验证 `addressed` | **PR 作者不可自消 `P0`**；作者回复/`👎`/`dismiss` 仅置为 `author_disputed_p0`，持续可见并永久阻断 `auto_approve`，直至人工审阅者放行或代码修复 |

## 3. Strictness 1–3 与确定性 1–5 评分

`core/scoring.py` 摒弃不可靠的 LLM 主观打分，完全依据未解决阻塞项数量与严重级别计算确定性 `1–5` 分。

### Strictness 档位（`.csr/config.json` 的 `strictness`，默认 `2`）

- **`1`（Verbose）**：`P0`、`P1` 与 `in_diff` `P2` 均阻塞合并（`in_diff` `P2` 对应 `4/5`）并发布行内评论。
- **`2`（Balanced，默认）**：仅 `P0` 与 `P1`（含 `outside_diff`）阻塞合并；`in_diff` `P2` 以精简非阻塞行内评论发布（不扣 `5/5` 分也不阻断 `auto_approve`），主评论 `### 问题清单` 统一以 `[▶](url)` 跳转链接索引；不支持行内评论的平台自动折叠至 `### 行内问题`。`outside_diff` `P2` 仍在 Diff 外评论中作为参考项。
- **`3`（Critical-only）**：`validate-pass2` 确定性抑制全部 `P2` 候选（原因码 `below_strictness_threshold`），仅报告与阻塞 `P0`/`P1`。

> 演进：[2026-12-26] 采用精简中文结构化评论排版：主评论移除 `What we checked` 切片列表与大段 `Advisory Notes`，默认 `strictness=2` 改为发布精简非阻塞行内 `P2` 并回填跳转链接；发布前自动裁剪越界 hunk 行号并容错 `approve_pr` 自批 422，同时通过 `ReviewState.summary_finding_ids` 兼容升级前在途 PR 的旧版摘要内 `P2` 标签。

### 确定性评分表

| 未解决阻塞项 | 评分 | 结论 | 合并门禁 |
| :--- | :--- | :--- | :--- |
| `>= 2` 个 `P0`，或安全/数据丢失类关键 `P0`（如 `security`、`data-loss`、`auth-bypass`、`*-injection` 等） | **`1/5`** | Critical problems — major rethink needed | 阻塞 |
| `1` 个 `P0`（含 `author_disputed_p0`），或 `>= 3` 个 `P1` | **`2/5`** | Significant bugs — needs rework | 阻塞 |
| `1–2` 个 `P1`（`0` 个 `P0`） | **`3/5`** | Implementation issues — address feedback first | 阻塞 |
| `>= 1` 个阻塞型 `in_diff` `P2`（仅 `strictness == 1`；`0` P0 / `0` P1） | **`4/5`** | Minor polish needed — small fixes recommended | 阻塞 |
| `0` 个未解决阻塞项 | **`5/5`** | Production ready — merge allowed | 允许（满足护栏则 `approve_pr`） |

## 4. Auto-Approve 实时护栏

`code-swarm-review publish` 在调用 `approve_pr` 前针对**线上实时 PR 状态**执行全量护栏校验，任一不满足即拒签：

1. 基线配置 `auto_approve.enabled == true` 且 `capabilities().supports_approve == true`；
2. 确定性评分严格 `score == 5` 且不存在任何 `author_disputed_p0`；
3. 实时 PR 状态 `state == "OPEN"`、`is_draft == false`、`head_sha` 与 `base_branch` 未在审查期间漂移，且认证用户 `viewer_login` 非 PR 作者本人（自审场景优雅跳过并记录 `skipped_self_pr`，避免触发 HTTP 422）；
4. 图风险等级满足 `risk_rank(risk_level) <= risk_rank(config.auto_approve.max_risk)`（默认 `"CRITICAL"`，可按仓收紧为 `LOW`/`MEDIUM`/`HIGH`）；
5. 变更路径（**同时检查重命名的旧路径与新路径**）无一命中 `config.auto_approve.exclude_paths`。

## 5. 结构化评论渲染与平台能力降级

`core/renderer.py` 与 `core/fingerprints.py` 产出结构化、可无损往返解析的 Markdown 评论：

- **顶层 PR Summary**：精简中文结构化排版——`## 置信度评分：X/5`、影响级别与一句话结论、折叠式 `注意事项`（过滤内部 `Oversized hunk` 拆分提示）、单行编号 `### 问题清单`（带 `[▶](url)` 行内跳转链接，无链接回退 `` `path:lines` (`F-xxx`) ``）、`### 变更摘要`、可选 `### 流程图`、紧凑 `<sub>` 页脚与隐藏 `<!-- csr:state ... -->` 状态标签。
- **行内评论与独立 Diff 外评论**：行内标题仅保留 `**[P0|P1|P2]** **短标题**` + 精简中文正文 + 可选 `同类受影响位置` 行（由 `merged_into` 合并生成）+ 可选 `suggestion` 块 + `<sub>\`F-xxx\`</sub>` 角标与 `<!-- csr:finding ... -->` 指纹；`outside_diff` 发现归入带 `<!-- csr:outside-diff version=1 -->` 标记的 `### Diff 外问题` 评论。
- **能力降级矩阵与发布容错**：
  - `supports_inline_comments=False`：行内发现按文件与行号折叠进 `### 行内问题`（含 `5/5` 场景，保留指纹与 `dismiss` 提示），`render_inline_comments` 返回空列表。
  - `supports_suggestions=False`（或行号经 hunk 裁剪发生变化）：将 `suggestion` 块降级为普通代码块，避免错位一键补丁。
  - `supports_comment_edit=False`：每轮发新顶层评论，`state` 同步读取最新 `csr:state`。
  - `supports_reactions=False` / `supports_thread_resolution=False`：平滑退化为依赖 `dismiss <ID>: <reason>` 回复与 commit diff 证据。
  - `supports_approve=False` 或平台拒绝自批（如 GitHub HTTP 422）：保留已发布的评论并记录原因于 `publish.json`，不中断发布退出码。
