---
name: csr-swarm-review
description: Use when 需要审查 Pull Request 或 Merge Request、在作者修复或异议后进行复审，或针对多文件 Diff 检查合并就绪度（包括使用内网 Git 平台的仓库）时使用。
---

# Swarm Review（图增强两阶段强收敛 PR 审查）

基于 `code-swarm-review` CLI 与 `codebase-memory-mcp` 编排的图增强、两阶段、强收敛代码审查工作流。

**违反规则字面要求即等同于违反规则精神。**

## 语言要求

- **全程使用简体中文**：在整个审查流程中，与用户的**一切问答、进度汇报、异常说明、最终结论**，以及写入 `<run_dir>/summary.txt` 的 PR 总结、Mermaid 图标签、Pass 1 缺陷描述和 Pass 2 证伪依据，**必须默认使用简体中文**（除非用户明确要求其他语言）。
- **保持机器协议字段原格式**：CLI 命令与参数、代码标识符、文件路径、JSON 键名、协议枚举值（如 `P0`/`P1`/`P2`、`FULL`/`INCREMENTAL`、`in_diff`/`outside_diff`、`CONFIRMED`/`REJECTED`、`reason_code`、`dismiss <ID>: <reason>` 以及 `<!-- csr:... -->` 标签）保持原格式，不得翻译。

## 核心架构约束

- **SCM 平台解耦**：一切 Git 托管平台操作必须通过 `code-swarm-review`（`SCMAdapter`）完成。严禁硬编码 `gh` 命令或私自执行临时 `git fetch` / `git worktree` 命令。
- **确定性切片硬边界**：`code-swarm-review slice` 确定性强制每个切片满足基线 `config.slicer` 上限（默认 `<= 15` 个文件、目标 `<= 499` 行且含 `50` 行尾部弹性，硬上限 `<= 549` 行）。严禁手工拆分或估算切片。
- **两阶段严格隔离**：Pass 1 锚定业务诉求、以高信噪比和具体反例产出 JSON 候选；Pass 2 **严格仅做过滤与对抗证伪**，绝不发明新发现。
- **基线分支策略安全**：配置、正向仓库宪法、审查规则与噪音记忆统一由 `preflight.json` 从 PR 的 base 分支读取，严禁信任 PR head 分支上的 `.csr/` 或宪法文件。
- **强制清理保障**：无论成功还是失败退出，临时 detached worktree 与临时 `codebase-memory-mcp` 图索引都必须清理干净。

## 审查流水线

默认直接执行 `code-swarm-review <subcommand> ...`；若环境中未找到 `code-swarm-review`，可通过 `uv tool install git+https://github.com/we-happy-do/code-swarm-review.git` 安装（仓内开发或未安装全局 CLI 时，可回退使用 `PYTHONPATH="$CSR_HOME" python3 -m core.cli <subcommand>`）。

### Step 0：Preflight、工作区检出与状态同步

```bash
code-swarm-review preflight \
  --pr <pr-ref> \
  --repo-root <repo-root>
```

可选参数：`--full`（在第 2 轮及以上强制全量 `FULL` diff）、`--intent-file <path>`（注入 UTF-8 业务诉求/目标/Non-Goals 文档，缺省或全空白时自动回退 PR 标题与正文）、`--provider <name>`（覆盖 SCM 提供方）、`--trust-working-tree-plugin`（允许在拉取 `base_sha` 之前执行未校验的工作区 `scm.plugin_module`）、`--keep-worktree`（清理时保留临时 worktree）、`--out <path>`（自定义输出路径）。

读取生成的 `preflight.json`（默认路径：`<repo-root>/.csr/runs/pr-<pr_key>/round-<round>/preflight.json`），记录以下关键字段：
- `run_dir`：`preflight.json` 所在目录
- `round`、`mode`（`FULL` 或 `INCREMENTAL`）
- `pr_info.base_sha`、`pr_info.head_sha`
- `review_intent_md`（确定性截断至 `<= 6000` UTF-8 字节的业务诉求上下文）与 `review_intent_source`（`"intent_file"`、`"pr_body"` 或 `"none"`）
- `checkout.checkout_path`、`checkout.is_temporary`、`checkout.graph_project_name`、`checkout.keep_worktree`
- `config`（基线分支 `.csr/config.json`）、`base_rules_md`（基线分支 `.csr/rules.md`）、`base_positive_rules_md`（从 `base_sha` 提取的正向仓库宪法与 `.csr/rules.md` 人工正向规范，不含噪音抑制区块）、`base_suppressed_rules_md`（`.csr/rules.md` 中的自动噪音抑制区块）、`constitution_sources`（已加载的正向规则来源路径列表）与 `base_noise_memory`（基线分支 `.csr/noise-memory.json`）
- `prior_state`（已同步的 `<!-- csr:state -->`、`<!-- csr:finding -->` 及分级异议状态，含 `author_disputed_p0`）
- `diff_path`（第 2 轮及以上且可用时为增量 diff，否则为 `full.diff`）与 `full_diff_path`

### Step 1：图索引与确定性切片

所有 `codebase-memory-mcp` 索引与查询均须针对 `checkout.checkout_path` 执行（当 `checkout.is_temporary` 为 `true` 时，绝不对脏主工作区建索引）。

1. 使用 `index_status` / `check_index_coverage` 检查 `checkout.graph_project_name` 的索引状态。
2. 若索引缺失或过期，在 `checkout.checkout_path` 上以项目名 `checkout.graph_project_name` 运行 `index_repository`（当 `checkout.is_temporary` 为 `true` 时显式传入 `index_worktree: true`；若异步运行则等待或检查 `index_status`）。
3. 若 `codebase-memory-mcp` 不可用，立即执行 Step 4 清理并用中文向用户报错停止。仅当用户明确同意降级为目录邻近度切片时，才允许向 `code-swarm-review slice` 传入 `--allow-no-graph`（这会在 `slices.json` 与 PR 总结中写入可见告警）。
4. 调用 `detect_changes` 分析影响面与耦合边（先以默认 `scope: "impact"` 配合 `via: true` 获取生产影响与耦合，再**额外**以 `scope: "tests"` 配合 `via: true` 捕获受影响测试边 `relation: "TESTS"`——两者为互斥枚举值），并结合 `trace_path` 与 `query_graph` 评估变更风险等级（`LOW`、`MEDIUM`、`HIGH` 或 `CRITICAL`）。涉及大规模重构或符号删除/改名时，若已分别索引 `base_project` 与 `target_project` 快照，可选调用 `compare_graphs` 检查遗漏调用方。对任意变更行数 `>= 500` 的文件，额外调用 `get_file_outline`。
5. 导出图耦合元数据与大文件大纲：
   - `<run_dir>/graph_edges.json`：对象数组（或 `{"edges": [...]}`），示例如下：
     ```json
     [
       {
         "source_file": "src/auth/middleware.py",
         "target_file": "src/auth/session.py",
         "weight": 2.0,
         "relation": "CALLS",
         "risk": "HIGH"
       }
     ]
     ```
     可选字段：`"risk_labels": ["auth", "concurrency"]`。
   - `<run_dir>/outlines.json`：以仓库相对路径为键，映射到含整数 `"start_line"` 或 `"line"` 的大纲项列表（若没有变更行数 `>= 500` 的文件，写入 `{}`）：
     ```json
     {
       "src/billing/engine.py": [{"start_line": 120}, {"start_line": 310}]
     }
     ```
6. 执行确定性切片（必须传入 `--base-sha <pr_info.base_sha>`，确保 `ignore_patterns` 来自基线分支；`code-swarm-review slice` 默认融合 `--base-sha` 历史 Git Co-Change 与 2-hop 共享邻居阻尼聚类/大连通分量社区切分，如需关闭共变融合可传入可选 `--no-co-change`）：

```bash
code-swarm-review slice \
  --diff-file <preflight.diff_path> \
  --out <run_dir>/slices.json \
  --graph-edges <run_dir>/graph_edges.json \
  --outlines <run_dir>/outlines.json \
  --repo-root <repo-root> \
  --base-sha <pr_info.base_sha>
```

确认 `<run_dir>/slices.json` 与紧凑单切片目录 `<run_dir>/slices/<slice_id>.json` 已生成，并**直接从标准输出**读取 `slice_count`、`total_diff_lines` 与 `slices` 路径索引。切片器会自动按 `production`/`test`/`docs` 分轨并结合高危隔离与亲和度装箱（高密度核心生产分量启用 `<= 5` 软文件上限，同轨微尾自动吸收），每切片满足基线 `slicer` 硬上限（默认 `1 <= len(files) <= 15` 且 `1 <= diff_lines <= 549`）。协调者**不要**读取整份 `slices.json` 正文。若省略 `--graph-edges` 且未显式传入 `--allow-no-graph`，`code-swarm-review slice` 会非零退出。

### Step 2：Pass 1 — 并行子代理高信噪比审查

1. 先创建输出目录，确保即使零切片 diff 也能让 `validate-pass2` 正常执行：

```bash
mkdir -p <run_dir>/pass1
```

2. 若 `code-swarm-review slice` 标准输出中 `"slice_count": 0`（如仅修改忽略/二进制文件或增量 diff 为空），跳过 Pass 1 分发并带着空的 `<run_dir>/pass1/` 直接进入 Step 3，以便 Pass 2 复核 `prior_updates`。
3. 否则，按 stdout `slices` 索引为每个切片各派发一个子代理（并发上限 `config.max_concurrency`，默认 `4`），使用 `references/pass1-slice-reviewer.md`。
4. 仅向每个子代理提供：
   - `slice_path`：stdout 索引中的单切片文件路径（`<run_dir>/slices/<slice_id>.json`，含 `track`，由子代理自行读取，严禁内联复写 `slices.json`）
   - `checkout.checkout_path` 与 `checkout.graph_project_name`
   - `mode`（`FULL` 或 `INCREMENTAL`）与 `round`（当前审查轮次整数）
   - `preflight.review_intent_md`（非空时透传，用于锚定业务 Goals/Acceptance 与 Non-Goals 边界）
   - `preflight.base_positive_rules_md`（正向仓库宪法与领域红线；**严禁**传入 `base_suppressed_rules_md` 或 `base_noise_memory`）
   - 目标输出文件路径：`<run_dir>/pass1/<slice_id>.json`
5. 等待全部切片写出符合 `Pass1Finding` 契约的 `<run_dir>/pass1/<slice_id>.json`（无缺陷切片同样必须写出 `{"slice_id": "<slice_id>", "findings": []}`）。

### Step 3：Pass 2 — 确定性预聚类、上下文预打包与仅过滤对抗证伪

1. 在派发 Pass 2 之前，先执行跨切片确定性预聚类与上下文预打包（Dossier），按 `(file, line_overlap)` 归并重复候选、为每簇代表项与历史未关闭发现（含 `related_locations`）预打包带行号紧邻源码窗口，并计算零候选短路信号：

```bash
code-swarm-review prepare-pass2 \
  --pass1-dir <run_dir>/pass1 \
  --preflight <run_dir>/preflight.json \
  --verdicts-out <run_dir>/pass2/verdicts.json \
  --out <run_dir>/pass2/clustered_pass1.json
```

   可选参数：`--context-lines <N>`（默认 `25`，控制每处预打包源码窗口的上下扩展行数）。
2. **零候选确定性短路**：读取 `prepare-pass2` 标准输出中的 `can_skip_pass2`：
   - 若 `"can_skip_pass2": true`（严格仅当 `cluster_count == 0` 且无历史未关闭发现时成立；`--verdicts-out` 已自动落盘合法空裁决 `{"verdicts": [], "prior_updates": {}}`），**直接跳过派发 Pass 2 子代理**，带着 `<run_dir>/pass2/verdicts.json` 进入 Step 4 `validate-pass2`。
   - 否则（存在任一待审簇或历史未关闭项，含 `strictness == 3` 下的 `P2` 候选，确保 Pass 2 保留升级严重级别的能力），派发单个 Pass 2 验证子代理（当 `config.pass2_model` 已配置且宿主运行时支持时使用对应模型），提示词使用 `references/pass2-adversarial.md`。
3. 向 Pass 2 提供：
   - `<run_dir>/pass2/clustered_pass1.json`（主输入 Dossier：已内嵌每簇 `canonical` 预打包 `code_snippet`、成员摘要 `member_notes`，以及精简 `review_context` 含 `mode`、`round`、`strictness`、`review_intent_md`、`open_prior_findings` 及其源码窗口、`prior_addressed_buckets`、`base_suppressed_rules_md`、`base_noise_memory`、`checkout`；避免再吞入冗余的整份 `preflight.json` 与全部 `pass1/*.json`）
   - `preflight.review_intent_md`（非空时透传，与 `clustered_pass1.json` 中的 `review_context.review_intent_md` 保持一致）
   - `checkout.checkout_path` 与 `checkout.graph_project_name`（仅在预打包窗口不足以证伪、需跨文件追踪调用链/上游守卫时按需调用 `codebase-memory-mcp` 或读盘）
   - 目标输出文件路径：`<run_dir>/pass2/verdicts.json`
4. Pass 2 **只能**针对 `<run_dir>/pass1/*.json` 中存在的 `temp_id`（通常为 `clustered_pass1.json` 中的代表项 `canonical_temp_id`）输出 `CONFIRMED` / `REJECTED` 裁决，并对 `review_context.open_prior_findings` 中的未关闭项输出 `prior_updates`（`"addressed"` 或 `"still_open"`）。同模式兄弟点位拒为 `duplicate` 时填写 `merged_into`，并对高危及带代码建议的 `CONFIRMED` 项执行修复建议前向核验（可选填写 `refined_suggested_fix` / `drop_suggested_fix_code`）。Pass 2 **严禁**新增任何发现。
5. 等待 `<run_dir>/pass2/verdicts.json` 写出完成。

### Step 4：确定性校验、发布与强制清理

1. 校验 Pass 2 裁决、自动展开预聚类别名、应用确定性护栏、合并兄弟位置与修复建议修正、计算 `1–5` 评分并评估自动批准条件：

```bash
code-swarm-review validate-pass2 \
  --preflight <run_dir>/preflight.json \
  --pass1-dir <run_dir>/pass1 \
  --verdicts <run_dir>/pass2/verdicts.json \
  --clusters <run_dir>/pass2/clustered_pass1.json \
  --risk-level <LOW|MEDIUM|HIGH|CRITICAL> \
  --out <run_dir>/final.json
```

   `validate-pass2` 会确定性执行：
   - 拦截任何未出现在 Pass 1 中的 `temp_id`（`invented_by_pass2`）
   - 自动将预聚类中同簇别名映射至主项裁决，并将 `REJECTED + duplicate + merged_into` 对应的兄弟坐标合并至主发现的 `related_locations`
   - 应用 Pass 2 对 `CONFIRMED` 项的 `refined_suggested_fix` 与 `drop_suggested_fix_code` 修正
   - 对 `severity == "P0"` 覆盖 `noise_suppressed`、`implausible_edge_case` 与 `out_of_incremental_scope` 拒绝（保证 `P0` 永不抑制且可打破增量锁），并对因本轮增量契约变更导致直接调用方新破损的 `P1` `outside_diff`（带 `trigger_source_symbol`）放行
   - 当 `config.strictness == 3` 时以 `below_strictness_threshold` 抑制全部 `P2` 候选
   - 与历史未关闭项（`duplicate`）及已授权异议指纹（`already_dismissed`）去重
   - 按 `config.strictness` 计算确定性 `1–5` 评分与 `auto_approve` 决策

2. 使用精简的**简体中文**撰写 `<run_dir>/summary.txt`（代码标识符、文件路径与 CLI 参数保留原样）：
   - 1 句话高层概括本次 PR 的核心变更
   - 2–5 条简短行为变更要点（每条 `<= 25` 个汉字）
   - 可选 1 句话验证/测试说明
   - **不要**包含逐轮变更日志、问题编号（`F-xxx`）复盘或 CI 表格。

   仅在存在较复杂调用流或架构变更时，可选撰写 `<run_dir>/diagram.mmd`（小改动直接省略）：节点数控制在 `<= 8` 个、使用简明中文标签，并以 `%%{init: {'theme': 'neutral', 'htmlLabels': false}}%%` 开头。

3. 渲染结构化精简中文 Markdown 审查输出（含 `<!-- csr:state ... -->`、按 `strictness` 规则生成的 `in_diff` 行内评论与主评论单行 `### 问题清单` `[▶](url)` 链接、以及独立的 `<!-- csr:outside-diff version=1 -->` 评论），经 `SCMAdapter` 发布并执行实时 SHA 的 `approve_pr` 门禁：

```bash
code-swarm-review publish \
  --preflight <run_dir>/preflight.json \
  --final <run_dir>/final.json \
  --summary-text <run_dir>/summary.txt \
  --out <run_dir>/publish.json
```

   如生成了 Mermaid 图，追加 `--mermaid-file <run_dir>/diagram.mmd`（如需覆盖 `preflight.json` 中记录的提供方，可追加 `--provider <name>`）。

4. **必须始终执行清理**（即使 Step 1–3 或 `publish` 失败也不例外）：

```bash
code-swarm-review cleanup \
  --preflight <run_dir>/preflight.json
```

   随后，当 `checkout.is_temporary` 为 `true` 且 `checkout.keep_worktree` 为 `false` 时，调用 `codebase-memory-mcp` 的 `delete_project` 删除 `checkout.graph_project_name`。

## 速查表

| 步骤 | 命令 / 工具 | 产物 |
| --- | --- | --- |
| 0. Preflight | `code-swarm-review preflight --pr <ref> --repo-root <root>` | `<run_dir>/preflight.json`、`full.diff`、可选 `incremental.diff` |
| 1a. 图分析 | `codebase-memory-mcp`：`index_status`、`check_index_coverage`、`index_repository`（临时 worktree 传 `index_worktree: true`）、`detect_changes`（默认 `scope: "impact"` + `via: true` 查生产影响，再额外 `scope: "tests"` + `via: true` 查 `TESTS` 边）、`trace_path`、`query_graph`、`compare_graphs`（可选，需同时索引 `base_project` 与 `target_project` 快照）、`get_file_outline` | `<run_dir>/graph_edges.json`、`<run_dir>/outlines.json` |
| 1b. 切片 | `code-swarm-review slice --diff-file ... --out ... --graph-edges ... [--allow-no-graph] [--no-co-change] --outlines ... --repo-root ... --base-sha ...` | `<run_dir>/slices.json` + `<run_dir>/slices/<slice_id>.json`（默认 `<= 15` 文件、`<= 549` 硬上限行；融合 `--base-sha` Co-Change、2-hop 聚类与分轨风险隔离） |
| 2. Pass 1 | 并行子代理（`references/pass1-slice-reviewer.md`） | `<run_dir>/pass1/<slice_id>.json` |
| 3a. 预聚类与打包 | `code-swarm-review prepare-pass2 --pass1-dir ... --preflight ... --verdicts-out ... [--context-lines <N>] --out ...` | `<run_dir>/pass2/clustered_pass1.json`（含 Dossier 源码窗口与 `can_skip_pass2`；可短路时自动写出空 `verdicts.json`） |
| 3b. Pass 2 | 仅过滤验证代理（`references/pass2-adversarial.md`） | `<run_dir>/pass2/verdicts.json` |
| 4a. 校验 | `code-swarm-review validate-pass2 --preflight ... --pass1-dir ... --verdicts ... --clusters ... --risk-level ... --out ...` | `<run_dir>/final.json` |
| 4b. 发布 | `code-swarm-review publish --preflight ... --final ... --summary-text ... [--mermaid-file ...] --out ...` | `<run_dir>/publish.json` |
| 4c. 清理 | `code-swarm-review cleanup --preflight ...` + `delete_project(checkout.graph_project_name)` | 移除临时 worktree 与临时图索引 |

运行 `code-swarm-review <subcommand> --help` 查看完整参数说明。

## 收敛机制、分级异议权限与评分

- **增量范围锁（第 2 轮及以上）**：`preflight` 默认基于 `last_reviewed_commit..head_sha` 进入 `mode: "INCREMENTAL"`（除非传入 `--full`）。存量未改动且未被本轮破坏的文件与符号对新的 `P1`/`P2` 上锁，一律以 `out_of_incremental_scope` 拒绝。严禁在未改动代码上留“可选后续优化”或 `[nit]` 评论。仅经证实的 `P0`，以及**因本轮增量契约变更导致直接调用方/被调方新破损且已标明 `trigger_source_symbol` 的 `P1` `outside_diff`** 可打破范围锁。
- **高轮次启发式边界校准与局部震荡提醒**：在 `INCREMENTAL` 第 2 轮起，针对正则、文本脱敏、白名单等启发式规则，当核心契约已满足、仅靠极端人工自然语言对抗组合触发边角时按 `P2` 处理并建议确定性替代方案（默认 `strictness=2` 下 `P2` 非阻塞，`strictness=1` 下沿用 `in_diff` `P2` 阻塞规则）；真实泄露与主路径回归照常定级，不得仅凭中文紧贴路径或轮次升高降级。若 `publish` 检测到相邻轮次同文件同类别出现“旧阻塞 `A` 本轮转 `addressed` 且同桶冒出不同指纹的新非 `P0` 阻塞 `B`”，会在 PR 总结的 `warnings` 中追加局部震荡提醒交由人工裁决，不改动 `final.json`、评分或 `P0` 保护。
- **分级线上异议权限**（由 `preflight` 强制执行）：
  - `P2`：作者或任意审阅者均可通过 `👎`、`dismiss <ID>: <reason>` 或静默 resolve 线程消解（普通回复如 `"Fixed in <sha>"` 不构成异议）。
  - `P1`：仅接受显式 `dismiss <ID>: <reason>`，或**同一操作者**的 `👎` 加非空拒绝理由回复。普通回复（如 `"Fixed in <sha>"`、`"Will fix"`）或静默 resolve 线程均保持 `P1` 打开，交由 Pass 2 复核代码是否真正修复。
  - `P0`：PR 作者**不可**自消 `P0`。作者的回复、`👎` 或 `dismiss` 仅会将其标为 `author_disputed_p0`（持续可见并阻断 `auto_approve`）。仅在代码修复经 Pass 2 验证为 `addressed`，或由**非作者审阅者**显式异议时才可关闭。
- **Strictness 与确定性评分（`core/scoring.py`）**：`config.strictness`（默认 `2`）控制 `P2` 处置方式——`1` 对 `in_diff` `P2` 阻塞合并并发布行内评论（对应 `4/5`）；`2` 发布精简的**非阻塞**行内 `P2` 评论（无其他阻塞项时仍保持 `5/5`），并在主评论 `### 问题清单` 中附 `[▶](url)` 跳转链接（不支持行内评论的平台自动折叠至 `### 行内问题`）；`3` 直接抑制 `P2`（`below_strictness_threshold`）。`validate-pass2` 计算确定性 `1–5` 分（任何未解决的 `P0`/`P1`，含 `outside_diff`，均阻塞 `5/5`；完整评分表见 `docs/wiki/convergence-scoring-and-rendering.md`）。
- **Auto-Approve 实时护栏与线程收口（`publish`）**：仅当 `score == 5` 且实时 PR 检查全部通过时触发 `approve_pr`（`auto_approve.enabled`、`supports_approve`、当前认证身份非 PR 作者本身否则优雅记为 `skipped_self_pr`、PR 处于 `OPEN` 且非 draft、`head_sha`/`base_branch` 未漂移、零 `author_disputed_p0`、`risk_level <= max_risk`，且变更/重命名旧新路径均未命中 `exclude_paths`）。当配置 `auto_resolve_addressed: true` 时，`publish` 还会对已验证修复（`addressed`）的本系统行内线程执行 best-effort 自动 resolve。

## 硬性禁令

- **严禁**直接执行 `gh pr view`、`gh pr diff`、`gh pr review`、`gh api` 或裸 `git fetch origin pull/...`——一律通过 `code-swarm-review`。
- **严禁**在 `.csr/worktrees/` 之外私自创建临时 worktree 或直接审查脏本地工作区——一律使用 `preflight.json` 给出的 `checkout.checkout_path`。
- **严禁**跳过 `code-swarm-review slice`、手工切片、把整份 `slices.json` 复写给子代理，或超基线 `slicer` 硬上限。
- **严禁**跳过 `<run_dir>/pass1/<slice_id>.json`、合并 Pass 1/Pass 2 或增加第 3+ 轮润色。
- **严禁**让 Pass 2 发明新发现或绕过 `validate-pass2`。
- **严禁**从 PR head 或 worktree 读 `.csr/` 或宪法文件——一律用 `preflight.json` 与 `--base-sha`。
- **严禁**在 `INCREMENTAL` 模式对未改动文件留 `P1`/`P2` 评论（含 `[nit]` / “可选后续优化”；仅经证实的 `P0` 及本轮增量契约破损且标明 `trigger_source_symbol` 的 `P1` `outside_diff` 例外）。
- **严禁**绕过 `code-swarm-review publish` 发 `Request Changes` / `Approve`，或跳过 `code-swarm-review cleanup` 与 `delete_project`。

## 必须拒绝的常见借口

| 借口 | 事实 |
| --- | --- |
| “直接跑 `gh pr diff` 比走 `code-swarm-review` 更快。” | 会破坏内网 `SCMAdapter` 解耦、基线安全策略加载与评论指纹状态同步。 |
| “我先在 `../review-pr-N` 建个临时目录，待会儿删。” | 会在 `.csr/worktrees/` 之外残留脏 worktree 并泄漏 `codebase-memory-mcp` 索引。应由 `preflight` + `cleanup` + `delete_project` 统一管理生命周期。 |
| “按 Auth/Billing/API/Migrations 分组比 `code-swarm-review slice` 更清楚。” | 手工分组会突破基线 `slicer` 上限并丢失图耦合边与风险隔离。 |
| “再加第 3 轮润色可以多找几个 Bug。” | 违背两阶段隔离架构；未经对抗证伪的额外轮次会重新引入噪音并破坏收敛性。 |
| “Pass 2 发现了个 Pass 1 漏掉的真 Bug，顺手加上吧。” | 违背仅过滤证伪契约，`validate-pass2` 会将其以 `invented_by_pass2` 直接拦截。 |
| “我在未改动文件上只留个 `[nit / 可选后续优化]`。” | 会破坏第 2 轮及以上的强收敛保证。除经证实的 `P0` 与本轮增量契约破损的 `P1` `outside_diff`（带 `trigger_source_symbol`）外，未改动文件上的候选必须以 `out_of_incremental_scope`、`trivial_nit` 或 `speculative_or_intent` 拒绝。 |
| “PR 作者给这个 `P0` 点了 👎，说明已异议消除。” | 作者不可自消 `P0`。它必须保持 `author_disputed_p0` 并持续阻断 `auto_approve`，直到代码修复或由非作者审阅者显式异议。 |
| “作者把这条 `P1` 线程静默 resolve 了，算已解决。” | 静默 resolve 仅对 `P2` 生效。没有 `dismiss <ID>: <reason>` 或同一操作者的 `👎` + 拒绝理由回复时，`P1` 必须保持打开状态交由 Pass 2 复核。 |

## 红旗信号 — 立即停手并纠偏

- 准备直接执行任何 `gh` 命令或 `git worktree add`
- 试图手工分组切片，或把整份 `slices.json` 读入上下文再复写给 Pass 1
- 任一切片超过基线 `slicer` 硬上限（默认 `15` 文件 / `549` 变更行）
- 写出 `temp_id` 不存在于 `pass1/*.json` 的 Pass 2 裁决
- 在第 2 轮及以上对未改动代码用“可选后续优化”或“非阻塞建议”打擦边球
- 将作者对 `P0` 的 `👎` 或回复当成 `dismissed`
- 结束审查时忘记执行 `code-swarm-review cleanup` 与 `delete_project`
