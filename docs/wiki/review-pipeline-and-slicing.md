---
title: 审查管线、Worktree 与图耦合切片
category: 审查管线
summary: Skill 1 四阶段管线、临时 Git Worktree 隔离、图耦合切片硬边界与 Pass 1/2 职责隔离
---

# 审查管线、Worktree 与图耦合切片

## 1. Skill 1 四阶段端到端管线

`swarm-review` 通过 4 个严格顺序阶段完成单轮或增量复审，所有产物写入主仓 `.csr/runs/pr-<pr_key>/round-<n>/`：

1. **Step 0 — Preflight、Checkout 与状态同步（`code-swarm-review preflight`，本地开发兼容 `python3 -m core.cli`）**：拉取 `PRInfo`，支持可选 `--intent-file <path>` 注入业务诉求上下文（缺省或全空白时自动回退 PR 标题与正文，确定性截断至 `<= 6000` UTF-8 字节写入 `review_intent_md` 与 `review_intent_source`），按条件决定原地或临时 worktree 检出，缺失 `base_sha` 时通过 `SCMAdapter.fetch_commit` 尝试补拉后再从 `base_sha` 读取 `.csr/` 策略并按正负分流加载仓库宪法（`base_positive_rules_md` 给 Pass 1，`base_suppressed_rules_md` 与 `base_noise_memory` 仅留给 Pass 2），同步线上 `<!-- csr:state -->`、`<!-- csr:finding -->`（含 `related_locations`）与分级异议状态，并决定审查模式（首轮或 `--full` 为 `FULL`，后续轮次默认 `INCREMENTAL`）。当分支经 `amend`/`fixup`/`rebase -i` 改写历史导致 `adapter.get_pr_diff` 报非祖先错误、但 `merge-base(pr_base_sha, last_commit) == merge-base(pr_base_sha, head_sha)` 时，通过 `SCMAdapter.fetch_commit` 按需补拉缺失对象并由 `core/git_ops.py:compute_same_base_tree_diff` 做两点树直比维持 `INCREMENTAL`（`preflight.json` 以 `incremental_source` 记录 `"same_head"`/`"range"`/`"same_base_tree"`/`"full"`）；仅当真正换基到新主干或历史不可达时才安全回退 `FULL` 并附 `warnings`。
2. **Step 1 — 图索引与确定性切片（`codebase-memory-mcp` + `code-swarm-review slice`）**：针对 `checkout.checkout_path` 索引（临时 worktree 显式传入 `index_worktree: true`）并启用高阶图查询（`detect_changes` 的 `scope` 为互斥枚举：先以默认 `scope: "impact"` 传 `via: true` 查生产影响与耦合，再**额外**以 `scope: "tests"` 传 `via: true` 补充 `TESTS` 边；`trace_path` 按需启用 `include_overrides: true`、`risk_labels: true`、`include_evidence: true` 与 `mode: "data_flow"`；大规模重构且已同时索引 `base_project` 与 `target_project` 快照时可选 `compare_graphs`），导出 `graph_edges.json` 与大文件 `outlines.json`，交由 `code-swarm-review slice` 默认融合 `--base-sha` 历史 Git Co-Change 与多信号图耦合分轨生成满足硬边界的 `slices.json`（可选 `--no-co-change` 关闭共变融合）。
3. **Step 2 & Step 3 — 两阶段隔离审查与确定性预聚类**：
   - **Pass 1（并行高召回）**：按 `config.max_concurrency`（默认 `4`）为每个 slice 分发独立子代理（`references/pass1-slice-reviewer.md`），传入 `base_positive_rules_md` 提升架构/领域红线召回，输出 `<run_dir>/pass1/<slice_id>.json`。空切片时跳过分发但保留空目录，继续执行 Pass 2 以复核历史未关闭项。
   - **Pass 1→Pass 2 预聚类与 Dossier 预打包（`code-swarm-review prepare-pass2`）**：按 `(file, line_overlap)` 确定性聚类跨切片重叠候选；传入 `--preflight` 时经 L1 有界读取并内嵌每簇 `canonical` 及历史未关闭项（含 `related_locations`）的带行号源码窗口与精简 `review_context`（含 `mode`、`round`、`strictness`、`open_prior_findings` 与按规范化 `(file, category)` 汇总的历史 `addressed` 原阻塞项 `prior_addressed_buckets`）；严格当 `cluster_count == 0` 且无历史未关闭项时返回 `can_skip_pass2: true`，并在传入 `--verdicts-out` 时直接落盘空裁决以短路跳过 Pass 2 代理。
   - **Pass 2（仅过滤对抗证伪）**：仅在 `can_skip_pass2` 为 `false` 时派发单次验证代理（可选 `config.pass2_model` 模型反转），优先基于 `clustered_pass1.json` 预打包源码窗口核验、按需调用 `codebase-memory-mcp` 证伪跨文件调用链，执行 `references/pass2-adversarial.md`（含同模式 `merged_into` 合并与修复建议前向核验），输出 `<run_dir>/pass2/verdicts.json`。
4. **Step 4 — 确定性校验、发布与清理（`validate-pass2` → `publish` → `cleanup`）**：自动展开预聚类别名、应用确定性护栏与建议修正、合并 `related_locations`、计算 `1–5` 评分与 `auto_approve` 决策，渲染并发布评论（含可选 `auto_resolve_addressed` 线程收口），最终在任何成功或失败路径下强制回收临时 worktree 与临时图索引。

## 2. 临时 Git Worktree 隔离生命周期

`core/worktree.py` 保证审查任意他人 PR 时绝不污染开发者本地工作区：

- **原地快速路径**：仅当本地 `HEAD == pr.head_sha` **且**已追踪工作区干净（`git status --porcelain --untracked-files=no` 为空）时直接原地审查（`is_temporary=False`）。
- **临时 Worktree 路径**：本地 `HEAD` 不一致或工作区存在未提交改动时，调用 `adapter.fetch_pr_head` 拉取 PR head 至临时引用 `refs/csr/pr-<id>`，在 `<repo_root>/.csr/worktrees/pr-<id>-<short_sha>` 创建 detached worktree，并以 `<repo>-csr-pr-<id>` 作为独立 `codebase-memory-mcp` 项目名建立索引。
- **脏残留与清理保证**：若上次异常退出遗留同名 worktree，先执行 `git worktree remove --force` + `git worktree prune`（孤立目录由 `worktree.py` 清理）再重建。退出时（除显式 `--keep-worktree` 外）必跑 `code-swarm-review cleanup` 移除临时 worktree 与 `refs/csr/pr-<id>`，并调用 `codebase-memory-mcp` 的 `delete_project` 删除临时图索引。

## 3. 图耦合确定性切片硬边界

`core/slicer.py` 强制执行以下不可突破的不变量（严禁由 LLM 手工按模块估算切片）：

- **硬容量上限与尾部弹性**：每个 slice 严格满足基线 `config.slicer` 配置边界——默认 `1 <= len(files) <= 15`、目标 `max_lines = 499`（仅计 hunk 内 `+`/`-` 行），叠加 `tail_slack_lines = 50` 尾部弹性缓冲，确定性硬天花板为 `max_lines + tail_slack_lines`（默认 `549` 行；设为 `0` 时严格不超过 `max_lines`）。图上下文仍以紧凑引用挂载，由 Pass 1 按需调用 `get_code_snippet` 读取。
- **忽略与特殊文件过滤**：基于 `base_sha` 的 `ignore_patterns` 过滤 lockfile、生成产物、压缩资源与二进制文件；纯重命名或全忽略 diff 返回空切片列表且不崩溃。
- **图耦合、分轨与亲和度风险隔离装箱（`core/slicing_graph.py` + `core/slicer_tracks.py` + `core/slicer_packing.py`）**：
  - **轨道隔离与软上限**：将 `production`、`test`、`docs` 文件分轨隔离（不跨轨混桶，同时保留完整 `graph_context.external_neighbors`）；对高密度核心生产连通分量（`> 5` 文件且 `>= 250` 行）启用 `<= 5` 文件的软上限避免核心逻辑过载，并在同轨内自动吸收 `< 30` 行的微尾切片以消除低效碎块子代理。
  - **静态图 + `base_sha` Git Co-Change 融合**：基于 `graph_edges.json`（`CALLS`/`IMPORTS`/`USES`/`TESTS` 等静态边）与 `--base-sha` 前历史提交（`core/git_ops.py:read_commit_file_history` 自动过滤 merge 提交与 `> 50` 文件批量格式化提交）计算的时间衰减 Jaccard 归一化 `CO_CHANGE` 边（`core/slicing_graph.py:build_co_change_edges`），构建轨道内无向加权文件耦合图（可用 `--no-co-change` 禁用，无 Git 历史时安全降级）。
  - **Hub 阻尼 2-hop 虚拟聚类边**：`core/slicing_graph.py:build_clustering_adjacency` 对共享同一未改动外部邻居的文件构造阻尼系数为 `two_hop_decay / log2(deg + 1)` 的 2-hop 虚拟边，仅当外部节点在可审查文件中的连接度处于 `[2, max_hub_degree]`（默认 `max_hub_degree=8`）时生效，防止公共工具文件触发全 PR 粘连；虚拟边仅参与聚类装箱，绝不写入 `slice.graph_context.edges`。
  - **大连通分量社区切分与亲和度风险隔离合并**：按连通分量总权重降序处理，超限时经 `partition_large_component`（确定性加权模块度贪心移动）切分再由 `pack_units_for_component` 贪心装箱，无耦合文件按目录与根目录高危分组装箱；随后经 `consolidate_buckets` 在同轨内执行亲和度 Best-Fit 合并——仅锁定大块 `oversized_hunk`（`> max_lines // 2`）而放行小尾块，按软上限合规、共享目录深度、同风险等级与紧凑度择优，阻止高危（`HIGH`/`CRITICAL`）切片与无关跨目录低危桶混拼，且任一方为微尾块（`<= tail_slack_lines`）时允许合并至硬天花板。
- **单文件超限拆分与尾块回并**：单文件 `diff_lines > max_lines + tail_slack_lines` 时，先按连续 hunk 组切分并在末尾两块合计不超硬天花板时回并；单个超大 hunk 优先按 `outlines.json` 函数/类边界切分（否则按固定行块切分）并同样对微尾块做回并，标记 `oversized_hunk: true` 且严格保证变更行总数守恒。
- **紧凑单切片落盘与零复写分发**：`code-swarm-review slice` 先安全校验并落盘同级 `slices/<slice_id>.json` 无缩进紧凑 JSON（拒绝符号链接/非目录并清理旧 `slice-*.json` 常规残留），成功后再写出聚合 `slices.json`，并在 stdout 输出轻量 `slices` 路径索引，避免协调者读取并复写全量 diff。
- **无图快速失败**：默认未提供 `--graph-edges` 时 `code-swarm-review slice` 直接非零退出；仅在人工显式批准并传入 `--allow-no-graph` 时降级为目录邻近度切片，并在 `slices.json` 与 PR 总结中打印可见警告。

## 4. Pass 1 与 Pass 2 职责隔离

- **Pass 1（高信噪比发现）**：仅接收单个 slice（含 `track`）、checkout 路径、图项目名、审查模式、业务诉求 `review_intent_md` 与正向仓库宪法 `base_positive_rules_md`（不接收噪音抑制记忆），先锚定业务 Goals/Non-Goals，结合多跳图查询提出带具体反例的 `P0`/`P1`/`P2` 缺陷假设；仅当契约变更源符号位于本切片时才报下游 `outside_diff`，测试/文档轨禁止跨文件重复报生产代码缺陷。
- **Pass 2（严格仅过滤证伪）**：
  - **禁止发明新发现**：只能对 Pass 1 的 `temp_id`（或其预聚类 `canonical_temp_id`）输出 `CONFIRMED`（可微调严重级别与修正 `suggested_fix`）或 `REJECTED`，并对 `prior_state` 中未关闭项（含 `related_locations`）给出 `addressed` / `still_open` 复核结论。任何不存在于 Pass 1 的 `temp_id` 会被 `validate-pass2` 确定性拦截并标记 `invented_by_pass2`。
  - **同模式合并与修复建议核验**：将同类兄弟点位拒为 `duplicate` 时通过 `merged_into` 指向代表项，由 `validate-pass2` 确定性挂载至主发现的 `related_locations` 并编码进 `<!-- csr:finding ... -->`；同时支持对高危或带代码建议的确认项进行前向核验，输出 `refined_suggested_fix` 与 `drop_suggested_fix_code`。
  - **纯计算证伪门槛与 P0/增量护栏**：对纯计算/算术口径中满足类型或 Schema 可空性的组合分支，禁止凭臆测以 `implausible_edge_case` 拒杀；`validate-pass2` 确定性覆盖针对 `P0` 的 `noise_suppressed`、`implausible_edge_case` 与 `out_of_incremental_scope` 拒绝，并放行本轮增量契约变更直接导致的 `P1` `outside_diff`（带 `trigger_source_symbol`）。
