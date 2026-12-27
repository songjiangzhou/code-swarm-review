---
title: 审查管线、Worktree 与图耦合切片
category: 审查管线
summary: Skill 1 四阶段管线、临时 Git Worktree 隔离、图耦合切片硬边界与 Pass 1/2 职责隔离
---

# 审查管线、Worktree 与图耦合切片

## 1. Skill 1 四阶段端到端管线

`swarm-review` 通过 4 个严格顺序阶段完成单轮或增量复审，所有产物写入主仓 `.csr/runs/pr-<pr_key>/round-<n>/`：

1. **Step 0 — Preflight、Checkout 与状态同步（`core.cli preflight`）**：拉取 `PRInfo`，按条件决定原地或临时 worktree 检出，从 `base_sha` 读取 `.csr/` 策略，同步线上 `<!-- csr:state -->`、`<!-- csr:finding -->` 与分级异议状态，并决定审查模式（首轮或 `--full` 为 `FULL`，后续轮次默认 `INCREMENTAL`）。
2. **Step 1 — 图索引与确定性切片（`codebase-memory-mcp` + `core.cli slice`）**：针对 `checkout.checkout_path` 索引（临时 worktree 显式传入 `index_worktree: true`）并启用高阶图查询（`detect_changes` 的 `scope` 为互斥枚举：先以默认 `scope: "impact"` 传 `via: true` 查生产影响与耦合，再**额外**以 `scope: "tests"` 传 `via: true` 补充 `TESTS` 边；`trace_path` 按需启用 `include_overrides: true`、`risk_labels: true`、`include_evidence: true` 与 `mode: "data_flow"`；大规模重构且已同时索引 `base_project` 与 `target_project` 快照时可选 `compare_graphs`），导出 `graph_edges.json` 与大文件 `outlines.json`，交由 `core.cli slice` 默认融合 `--base-sha` 历史 Git Co-Change 与多信号图耦合生成满足硬边界的 `slices.json`（可选 `--no-co-change` 关闭共变融合）。
3. **Step 2 & Step 3 — 两阶段隔离审查**：
   - **Pass 1（并行高召回）**：按 `config.max_concurrency`（默认 `4`）为每个 slice 分发独立子代理（`prompts/pass1-slice-reviewer.md`），输出 `<run_dir>/pass1/<slice_id>.json`。空切片时跳过分发但保留空目录，继续执行 Pass 2 以复核历史未关闭项。
   - **Pass 2（仅过滤对抗证伪）**：单次验证代理（可选 `config.pass2_model` 模型反转）读取全部 Pass 1 JSON 与 `preflight.json`，执行 `prompts/pass2-adversarial.md`，输出 `<run_dir>/pass2/verdicts.json`。
4. **Step 4 — 确定性校验、发布与清理（`validate-pass2` → `publish` → `cleanup`）**：应用确定性护栏、计算 `1–5` 评分与 `auto_approve` 决策，渲染并发布评论，最终在任何成功或失败路径下强制回收临时 worktree 与临时图索引。

## 2. 临时 Git Worktree 隔离生命周期

`core/worktree.py` 保证审查任意他人 PR 时绝不污染开发者本地工作区：

- **原地快速路径**：仅当本地 `HEAD == pr.head_sha` **且**已追踪工作区干净（`git status --porcelain --untracked-files=no` 为空）时直接原地审查（`is_temporary=False`）。
- **临时 Worktree 路径**：本地 `HEAD` 不一致或工作区存在未提交改动时，调用 `adapter.fetch_pr_head` 拉取 PR head 至临时引用 `refs/csr/pr-<id>`，在 `<repo_root>/.csr/worktrees/pr-<id>-<short_sha>` 创建 detached worktree，并以 `<repo>-csr-pr-<id>` 作为独立 `codebase-memory-mcp` 项目名建立索引。
- **脏残留与清理保证**：若上次异常退出遗留同名 worktree，先执行 `git worktree remove --force` + `git worktree prune`（孤立目录由 `worktree.py` 清理）再重建。退出时（除显式 `--keep-worktree` 外）必跑 `core.cli cleanup` 移除临时 worktree 与 `refs/csr/pr-<id>`，并调用 `codebase-memory-mcp` 的 `delete_project` 删除临时图索引。

## 3. 图耦合确定性切片硬边界

`core/slicer.py` 强制执行以下不可突破的不变量（严禁由 LLM 手工按模块估算切片）：

- **硬容量上限**：每个 slice 严格满足 `1 <= len(files) <= 10` **且** `1 <= diff_lines <= 499`（仅统计 hunk 内 `+` 与 `-` 变更行，不含 `+++`/`---` 文件头；图上下文以紧凑符号/调用者引用挂载，由 Pass 1 按需调用 `get_code_snippet` 读取）。
- **忽略与特殊文件过滤**：基于 `base_sha` 的 `ignore_patterns` 过滤 lockfile、生成产物、压缩资源与二进制文件；纯重命名或全忽略 diff 返回空切片列表且不崩溃。
- **图耦合优先装箱（多信号融合）**：
  - **静态图 + `base_sha` Git Co-Change 融合**：基于 `graph_edges.json`（`CALLS`/`IMPORTS`/`USES`/`TESTS` 等静态边）与 `--base-sha` 前历史提交（`core/git_ops.py:read_commit_file_history` 自动过滤 merge 提交与 `> 50` 文件批量格式化提交）计算的时间衰减 Jaccard 归一化 `CO_CHANGE` 边（`core/slicing_graph.py:build_co_change_edges`），构建无向加权文件耦合图（可用 `--no-co-change` 禁用，无 Git 历史时安全降级）。
  - **Hub 阻尼 2-hop 虚拟聚类边**：`core/slicing_graph.py:build_clustering_adjacency` 对共享同一未改动外部邻居的文件构造阻尼系数为 `two_hop_decay / log2(deg + 1)` 的 2-hop 虚拟边，仅当外部节点在可审查文件中的连接度处于 `[2, max_hub_degree]`（默认 `max_hub_degree=8`）时生效，防止公共工具文件触发全 PR 粘连；虚拟边仅参与聚类装箱，绝不写入 `slice.graph_context.edges`。
  - **大连通分量确定性社区切分与装箱**：按连通分量总权重降序处理；当连通分量超出 `max_files`（`10`）或 `max_lines`（`499`）时，`core/slicing_graph.py:partition_large_component` 采用确定性加权模块度贪心移动（Louvain Phase 1 + 字典序最小规范成员平局决胜）切分为紧耦合子社区再贪心装箱；无耦合文件按目录邻近度装箱。
- **单文件超限拆分**：单文件 `diff_lines >= 500` 时，先按连续 hunk 组切分至 `< 500` 行；若单个不可分 hunk 仍超限（如新建超大文件），优先按 `outlines.json` 中的函数/类起始行切分，否则按固定行块切分并标记 `oversized_hunk: true`，同时保证变更行总数守恒。
- **无图快速失败**：默认未提供 `--graph-edges` 时 `core.cli slice` 直接非零退出；仅在人工显式批准并传入 `--allow-no-graph` 时降级为目录邻近度切片，并在 `slices.json` 与 PR 总结中打印可见警告。

## 4. Pass 1 与 Pass 2 职责隔离

- **Pass 1（高召回发现）**：仅接收单个 slice、checkout 路径、图项目名与审查模式，结合多跳图查询提出具体可复现的 `P0`/`P1`/`P2` 缺陷假设（严禁纯格式/lint 与赞美）。跨 slice 重叠报告由 `dedup_pass1_findings` 按同文件、同分类且行距 `<= 5` 行合并并保留更高严重级别。
- **Pass 2（严格仅过滤证伪）**：
  - **禁止发明新发现**：只能对 Pass 1 的 `temp_id` 输出 `CONFIRMED`（可微调严重级别）或 `REJECTED`，并对 `prior_state` 中未关闭项给出 `addressed` / `still_open` 复核结论。任何不存在于 Pass 1 的 `temp_id` 会被 `validate-pass2` 确定性拦截并标记 `invented_by_pass2`。
  - **强制拒绝原因码**：`upstream_guarded`、`factually_incorrect`、`speculative_or_intent`、`trivial_nit`、`noise_suppressed`、`already_dismissed`、`out_of_incremental_scope`、`duplicate`、`below_strictness_threshold`。
  - **P0 护栏覆盖**：`validate-pass2` 确定性覆盖针对 `P0` 的 `noise_suppressed`、`implausible_edge_case` 与 `out_of_incremental_scope` 拒绝，防止关键缺陷被噪音规则或增量锁误杀。
