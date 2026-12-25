---
title: 收敛机制、确定性评分与渲染降级
category: 收敛与门禁
summary: 增量范围锁、分级异议权限、strictness 1–3 与 1–5 确定性评分、auto_approve 护栏及 Greptile 降级渲染
---

# 收敛机制、确定性评分与渲染降级

## 1. 跨轮增量范围锁与收敛保障

为避免“修复旧问题后又在未改动代码上冒出新 nit”的不收敛死循环，第 2 轮及以上复审遵循三项铁律：

- **增量范围锁（Incremental Scope Lock）**：`preflight` 默认进入 `INCREMENTAL` 模式，仅对 `last_reviewed_commit..head_sha` 及其图邻域切片（除非显式传入 `--full`）。未改动文件/符号对新 `P1`/`P2` 上锁，候选项一律以 `out_of_incremental_scope` 拒绝，严禁在未改动代码上留 `[nit]` 或“可选后续优化”。仅经证实的 `P0` 漏报或回归可打破范围锁。
- **无噪音线程更新**：第 2 轮起只更新顶层 PR Summary（将已修复项迁入 `Resolved: X/Y`），不在历史行内线程上追加机器人回复，保持时间线干净并最小化 `SCMAdapter` 接口面。
- **严格子集与去重**：Pass 2 经 `validate-pass2` 校验后，输出严格为 Pass 1 候选子集，并与历史未关闭项（`duplicate`）及已授权异议指纹（`already_dismissed`）确定性去重。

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
- **`2`（Balanced，默认）**：仅 `P0` 与 `P1`（含 `outside_diff`）阻塞合并并发布行内评论；全部 `P2`（含 `in_diff` 与 `outside_diff`）作为非阻塞建议折叠进 PR Summary 的 `#### Advisory Notes`（保留 `<!-- csr:finding ... -->` 指纹便于异议与追踪）。
- **`3`（Critical-only）**：`validate-pass2` 确定性抑制全部 `P2` 候选（原因码 `below_strictness_threshold`），仅报告与阻塞 `P0`/`P1`。

> 演进：[2026-12-24] 早期设计稿曾将默认模式下的 `in_diff` `P2` 视为 `4/5` 阻塞项；后续演进引入 `strictness 1–3`（默认 `2`），将常规 `P2` 转为非阻塞 `Advisory Notes`，仅在 `strictness == 1` 时保留 `4/5` 阻塞行为，并将评分口径统一为 `1–5`。

### 确定性评分表

| 未解决阻塞项 | 评分 | 结论 | 合并门禁 |
| :--- | :--- | :--- | :--- |
| `>= 2` 个 `P0`，或安全/数据丢失类关键 `P0`（如 `security`、`data-loss`、`auth-bypass`、`*-injection` 等） | **`1/5`** | Critical problems — major rethink needed | 阻塞 |
| `1` 个 `P0`（含 `author_disputed_p0`），或 `>= 3` 个 `P1` | **`2/5`** | Significant bugs — needs rework | 阻塞 |
| `1–2` 个 `P1`（`0` 个 `P0`） | **`3/5`** | Implementation issues — address feedback first | 阻塞 |
| `>= 1` 个阻塞型 `in_diff` `P2`（仅 `strictness == 1`；`0` P0 / `0` P1） | **`4/5`** | Minor polish needed — small fixes recommended | 阻塞 |
| `0` 个未解决阻塞项 | **`5/5`** | Production ready — merge allowed | 允许（满足护栏则 `approve_pr`） |

## 4. Auto-Approve 实时护栏

`core.cli publish` 在调用 `approve_pr` 前针对**线上实时 PR 状态**执行全量护栏校验，任一不满足即拒签：

1. 基线配置 `auto_approve.enabled == true` 且 `capabilities().supports_approve == true`；
2. 确定性评分严格 `score == 5` 且不存在任何 `author_disputed_p0`；
3. 实时 PR 状态 `state == "OPEN"`、`is_draft == false`，且 `head_sha` 与 `base_branch` 未在审查期间漂移；
4. 图风险等级满足 `risk_rank(risk_level) <= risk_rank(config.auto_approve.max_risk)`（默认 `"CRITICAL"`，可按仓收紧为 `LOW`/`MEDIUM`/`HIGH`）；
5. 变更路径（**同时检查重命名的旧路径与新路径**）无一命中 `config.auto_approve.exclude_paths`。

## 5. Greptile 风格渲染与平台能力降级

`core/renderer.py` 与 `core/fingerprints.py` 产出结构化、可无损往返解析的 Markdown 评论：

- **顶层 PR Summary**：含 `Confidence Score: X/5`、结论、`#### Findings`（`5/5` 时替换为 `#### What we checked`）、`#### Advisory Notes`（`strictness=2` 下的非阻塞 `P2`）、`#### Summary`、可选 Mermaid 图、页脚（`Reviews (N)` | `Last reviewed commit` | `Resolved: X/Y`）及隐藏状态标签 `<!-- csr:state version=1 round=... commit=... score=... open=... -->`。
- **行内评论与独立 Outside-Diff 评论**：每条发现携带 12 位确定性 `sha256` 指纹 `<!-- csr:finding version=1 id=... fp=... severity=... category=... scope=... round=... -->`；`outside_diff` 发现统一归入带 `<!-- csr:outside-diff version=1 -->` 标记的独立评论，并附 `dismiss <ID>: <reason>` 语法提示。
- **能力降级矩阵**：
  - `supports_inline_comments=False`：行内发现按文件与行号折叠进 Summary（保留指纹与 `dismiss` 提示），`render_inline_comments` 返回空列表。
  - `supports_suggestions=False`：将 GitHub `suggestion` 块降级为标准带语言标记的代码块。
  - `supports_comment_edit=False`：每轮发新顶层评论，`state` 同步读取最新 `csr:state`。
  - `supports_reactions=False` / `supports_thread_resolution=False`：平滑退化为依赖 `dismiss <ID>: <reason>` 回复与 commit diff 证据。
  - `supports_approve=False`：仍发布 `5/5` 结论，跳过 `approve_pr`。
