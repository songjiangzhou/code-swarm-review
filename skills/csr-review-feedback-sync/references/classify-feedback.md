# 反馈意图分类契约

将 `.csr/feedback/<YYYY-MM-DD>-<safe_branch>.json` 中采集到的每一条审查发现，分类并转换为可供 `python3 -m core.cli memory-update` 消费的 `FeedbackRecord` JSON 文件。

## 语言要求

- **描述字段与完成回复一律使用简体中文**：每条记录的 `summary`、`human_rationale` 以及完成后给协调者的回复，**必须使用简体中文**撰写（代码标识符、文件路径、原始英文关键字可原样引用）。
- **协议字段保持英文原格式**：JSON 键名、`outcome`（`ADOPTED`/`DISMISSED_EXPLICIT`/`DISPUTED_FALSE_POSITIVE`/`IGNORED_IMPLICIT`）、`severity`、`category`、`path_glob`、`pattern_slug`、`pr_id`、`finding_id`、`fp` 严格保持约定格式。

## 输入说明

- 由 `python3 -m core.cli sync-fetch` 写出的采集文件：
  - `pr_count`：日期窗口内已合并 PR 总数（整数）
  - `findings`：采集条目数组，包含 `pr_id`、`finding_id`、`fp`、`severity`、`category`、`diff_scope`、`round`、`reviewed_commit`、`diff_fallback`、`file`、`start_line`、`end_line`、`is_resolved`、`is_outdated`、`comment_body`、`thumbs_up`、`thumbs_down`、`replies`、`dismiss_commands` 以及 `adoption_evidence`（`touched_lines_changed`、`hunk_excerpt`）
- `out_path`：目标 `classified.json` 文件路径

## 分类规则

严格按照以下优先级，为每条发现分配且仅分配一个 `outcome`：

1. **`DISPUTED_FALSE_POSITIVE`**：人类回复或 `dismiss_commands` 理由明确指出该发现存在事实性错误（例如上游已有守卫拦截、路径不可达、误读符号或 API 契约）。
2. **`DISMISSED_EXPLICIT`**：存在 `dismiss_commands` 记录、`thumbs_down > 0`，或人类明确回复拒绝（如 `"by design"`、`"won't fix"`、“无需修改”、“有意为之”），但未声称存在事实性错误。
3. **`ADOPTED`**：满足 `thumbs_up > 0` / 正向确认回复，或者 `adoption_evidence.touched_lines_changed` 为 `true` 且 `adoption_evidence.hunk_excerpt` 确实修复了 `comment_body` 描述的缺陷。
   - 当 `diff_fallback` 为 `true`（例如发生 force-push/rebase 或旧轮次提交被覆盖）时，选择 `ADOPTED` 前必须仔细核对 `hunk_excerpt` 是否真正落地了建议修复——切勿将附近行的无关改动误判为采纳。
4. **`IGNORED_IMPLICIT`**：既无正向采纳证据，也无显式异议或误报反驳（PR 在未处理被标记代码行的情况下直接合并）。

## 字段归一化规则

- **原样保留**采集条目中的 `pr_id`、`finding_id`、`fp` 与 `severity`：
  - `pr_id` 与 `finding_id` 在 `memory-update` 中共同构成幂等键（`pr_id:finding_id`）。
  - 严禁将 `P0` 降级为 `P1`/`P2`——`memory-update` 依赖 `severity == "P0"` 执行 `P0` 永不抑制护栏并写入 `false_positive_calibration`。
- `category`：来自采集条目的小写连字符分类（例如 `"null-safety"`、`"style"`、`"security"`）。
- `path_glob`：当多个文件共享同一模式时，将 `file` 泛化为最窄且有意义的 POSIX glob（例如 `"src/auth/*.py"`；若仅针对单文件则保留精确路径 `"src/app.py"`）。避免使用过于宽泛的 `"**"`。
- `pattern_slug`：简短的小写连字符英文标识，用于命名可复用的缺陷/噪音模式（例如 `"unchecked-none-return"`、`"avoid-strip-on-token"`）。跨 PR 属于同一模式的发现应使用一致的 `(category, path_glob, pattern_slug)` 三元组，以确保计数器正确聚合。
- `summary`：简明单行中文模式描述。
- `thumbs_up` / `thumbs_down`：原样复制自采集条目的非负整数。
- `human_rationale`：对人类回复或 `dismiss_commands` 理由的简明中文提炼（无则填空字符串 `""`）。针对 `P0` 的 `DISPUTED_FALSE_POSITIVE`，务必提取具体引用的上游守卫，以便 Pass 2 校准可直接落地执行。

## 输出文件 Schema

向 `out_path` 写入严格合法的 JSON，格式为 `{"pr_count": <int>, "records": [...]}`（原样复制采集文件中的 `pr_count`，确保零发现的已合并 PR 仍计入每日指标）：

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
      "path_glob": "src/app.py",
      "pattern_slug": "unchecked-none-return",
      "summary": "refresh_token 返回 None 时缺少空值检查",
      "outcome": "ADOPTED",
      "thumbs_up": 1,
      "thumbs_down": 0,
      "human_rationale": "已通过显式 None 守卫修复"
    },
    {
      "pr_id": "42",
      "finding_id": "F-002",
      "fp": "b2c3d4e5f601",
      "severity": "P2",
      "category": "style",
      "path_glob": "src/*.py",
      "pattern_slug": "avoid-strip-on-token",
      "summary": "建议避免对不透明令牌调用 strip",
      "outcome": "DISMISSED_EXPLICIT",
      "thumbs_up": 0,
      "thumbs_down": 1,
      "human_rationale": "有意进行的令牌规范化处理"
    },
    {
      "pr_id": "41",
      "finding_id": "F-003",
      "fp": "c3d4e5f60102",
      "severity": "P0",
      "category": "security",
      "path_glob": "src/auth/*.py",
      "pattern_slug": "missing-tenant-check",
      "summary": "内部处理器缺少租户 ID 校验",
      "outcome": "DISPUTED_FALSE_POSITIVE",
      "thumbs_up": 0,
      "thumbs_down": 0,
      "human_rationale": "API 网关中间件已在路由分发前强制校验租户作用域"
    },
    {
      "pr_id": "40",
      "finding_id": "F-004",
      "fp": "d4e5f6010203",
      "severity": "P2",
      "category": "performance",
      "path_glob": "src/jobs/*.py",
      "pattern_slug": "repeated-config-load",
      "summary": "循环内重复加载静态配置",
      "outcome": "IGNORED_IMPLICIT",
      "thumbs_up": 0,
      "thumbs_down": 0,
      "human_rationale": ""
    }
  ]
}
```

## 完成回复

写入 `out_path` 后，仅用简体中文简短回复：`out_path`、`pr_count`、记录总数以及各 `outcome` 的计数。
