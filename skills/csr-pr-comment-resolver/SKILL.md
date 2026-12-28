---
name: csr-pr-comment-resolver
description: Use when 需要针对给定 PR ID 或 PR 链接处理代码检视意见、逐条评估并表态点赞（👍）或点踩（👎）、仅修复采纳的意见并在验证后将已修复线程标记为已解决（包括使用内网 Git 平台的仓库）时使用。
---

# PR Comment Resolver（PR 检视意见分诊、表态与定向修复）

基于 `code-swarm-review` CLI（`fetch-comments`、`apply-reactions`、`resolve-comments`）编排的 PR 检视意见处理工作流：拉取未解决检视意见 → AI 读码评估并呈报分诊清单待用户确认 → 统一回写 👍/👎 → 仅针对 👍 修改代码并验证 → 确认提交/推送后仅将已修复的 👍 线程标记为已解决。

**违反规则字面要求即等同于违反规则精神。**

## 语言要求

- **全程使用简体中文**：在整个流程中，与用户的**一切问答、分诊清单、评估理由、验证汇报与最终总结**，以及写入 `triage.json` 的 `reason` 和回复审阅者的说明，**必须默认使用简体中文**（除非用户明确要求其他语言）。
- **保持机器协议字段原格式**：CLI 命令与参数、代码标识符、文件路径、JSON 键名（`item_id`、`vote`、`reason`、`reply_body`、`decisions`、`resolved`）与协议枚举值（`up`、`down`、`+1`、`-1`、`P0`/`P1`/`P2`、`dismiss <ID>: <reason>`）保持原格式，不得翻译。

## 核心架构约束

- **SCM 平台解耦**：一切拉取检视意见、添加 👍/👎 表情反应、回复线程与标记线程已解决操作，**必须**通过 `code-swarm-review`（`SCMAdapter`）完成。严禁直接执行 `gh pr view`、`gh pr checkout`、`gh api` 或手写 GraphQL mutation。
- **半自动分诊门禁（先确认、后表态与改码）**：AI 先阅读源码上下文并输出逐条分诊建议（建议 `👍 修改` 或 `👎 不改` 及一句话理由），**必须等待用户明确确认或调整清单后**，才能执行 `apply-reactions`、修改代码或执行 `resolve-comments`。即使用户催促“时间紧直接全干完”，在未给出最终确认的逐条裁决前也不得跳过分诊确认步骤（除非用户已明确逐条指定每条意见的赞/踩结论）。
- **严格区分 👍 与 👎**：仅对最终确认为 `vote: "up"` 的检视意见修改代码；所有 `vote: "down"` 的意见严禁修改代码，也严禁标记为已解决。`resolve-comments` 在核心层强制执行 fail-closed 护栏——一旦 `--resolutions` 中混入 `down`、未表态或未知 `item_id`，命令将在任何远程写操作前直接报错中止。
- **先验证后解决、默认不擅自推送**：必须先完成代码修改并通过受影响测试/检查验证；在提交或推送到 PR 分支前须向用户展示改动与验证结果并征得确认（默认绝不静默执行 `git push`），随后才对已实际修复并验证通过的 👍 线程执行 `resolve-comments`。
- **能力降级与 `swarm-review` 协同**：内网平台若 `supports_reactions=False` 或 `supports_thread_resolution=False`，CLI 会自动降级为线程回复或顶层 PR 评论并统计 `degraded_count`。点踩默认仅打 👎 不刷回复；仅对需要本 PR 消噪的 `swarm-review` `P1` 意见（或经用户确认需要沉淀跨 PR 降噪依据的过设计噪声），在 `triage.json` 附带简明 `reply_body`（`P1` 用 `dismiss <ID>: <reason>`）；`P0` 意见受分级异议规则约束，作者不可自消。

## 四步处理流水线

默认直接执行 `code-swarm-review <subcommand> ...`；若环境中未找到 `code-swarm-review`，可通过 `uv tool install git+https://github.com/we-happy-do/code-swarm-review.git` 安装（仓内开发或未安装全局 CLI 时，可回退使用 `PYTHONPATH="$CSR_HOME" python3 -m core.cli <subcommand>`）。

### Step 1：拉取 PR 检视意见（`fetch-comments`）

支持直接传入 PR 编号/ID 或完整 PR 链接：

```bash
code-swarm-review fetch-comments \
  --pr <pr-ref> \
  --repo-root <repo-root>
```

可选参数：`--include-resolved`（包含已解决线程）、`--csr-only`（仅拉取 `code-swarm-review` 产生的评论）、`--provider <name>`（覆盖 SCM 提供方）、`--trust-working-tree-plugin`（显式信任偏离默认分支的工作区 `scm` 插件配置）、`--out <path>`（自定义输出路径）。

读取生成的 `comments.json`（默认路径：`<repo-root>/.csr/runs/pr-<pr_key>/comments/comments.json`），核对：
- `pr_info.head_branch`、`pr_info.head_sha`、`pr_info.url`、`pr_info.state`
- `capabilities`（`supports_reactions`、`supports_thread_resolution`、`supports_inline_comments`）
- `items`（每条含 `item_id` 如 `T-001`、`kind`、`thread_id`、`comment_id`、`file`、`start_line`、`line`、`author_login`、`body`、`thumbs_up`、`thumbs_down`、`replies`、`csr_finding`）

若 `items` 为空，直接用简体中文告知用户该 PR 当前没有待处理的未解决检视意见并结束流程。同时核对本地仓库当前分支是否与 `pr_info.head_branch` 一致（若不一致，在展示分诊清单时一并提醒用户确认切换分支）。

### Step 2：读码评估与人工确认分诊（不可跳过）

1. 逐条打开 `items` 涉及的本地源码文件与上下文，按最小改动与 YAGNI 原则核实每条检视意见是否真实有效：
   - 存在真实缺陷、边界遗漏或明确契约/安全隐患 → 建议 `up`（👍 修改）
   - 属于过设计（无真实故障路径的过度抽象、假设性未来扩展、超出当前 PR 范围的重构/拆层）、误报、已有上游守卫或无需采纳的风格噪声 → 建议 `down`（👎 不改）
2. 向用户输出精简中文分诊表，包含以下列：
   - `item_id`、`文件:行号`、`来源/级别`（含已有 👍/👎）、`意见摘要`、`建议表态（👍 修改 / 👎 不改）`、`评估理由`
3. **明确暂停等待用户确认**（用户可整体同意或微调任意条目的 `up`/`down` 及点踩回复说明）。
4. 收到用户确认后，按用户最终裁决写出 `<run_dir>/triage.json`（位于 `comments.json` 同目录）：

```json
{
  "decisions": [
    {
      "item_id": "T-001",
      "vote": "up",
      "reason": "确实缺少空值判断，存在运行期异常风险"
    },
    {
      "item_id": "T-002",
      "vote": "down",
      "reason": "团队规范允许该简称，保持上下文命名一致",
      "reply_body": "团队现有命名规范允许该写法，为保持一致暂不修改。"
    }
  ]
}
```

字段约束：`vote` 仅允许 `"up"` 或 `"down"`；`reply_body` 为可选字段（点踩默认只打 👎 不刷回复；仅对需消噪的 `swarm-review` `P1` 或用户明确希望记录降噪依据的条目，在确认后填写简短理由或 `dismiss <ID>: <reason>`）。

### Step 3：回写点赞与点踩（`apply-reactions`）

```bash
code-swarm-review apply-reactions \
  --comments <run_dir>/comments.json \
  --decisions <run_dir>/triage.json \
  --repo-root <repo-root>
```

可选参数：`--provider <name>`、`--out <path>`（默认写入 `<run_dir>/reactions.json`）。核对标准输出的 `applied_count`、`up_count`、`down_count`、`degraded_count` 与 `reply_count`。

### Step 4：定向修复 👍 项、验证并标记已解决（`resolve-comments`）

1. **仅修改 `vote == "up"` 的条目**：逐条落实代码修复与对应单测；**严禁**改动任何 `vote == "down"` 意见指向的代码。
2. **运行验证**：执行受影响的单元测试、静态检查或项目标准检查命令，确认全部通过并读取实际输出（不得跳过验证或凭推测宣称通过）。
3. **汇报改动与提交/推送确认**：向用户展示修改文件清单、`git diff` 摘要与测试通过证据。
   - **默认不自动执行 `git push`**；等待用户确认后再执行 `git commit` / `git push`（或由用户自行推送）。
   - 若某条 `up` 意见因冲突或阻塞未能完成修复，**不得**将其列入 `resolutions.json`，须如实向用户说明原因。
4. **写出 `<run_dir>/resolutions.json`**（仅包含本轮实际已修复并验证通过的 `up` 条目，可选附带简洁 `reply_body` 如修复说明与提交号）：

```json
{
  "resolved": [
    {
      "item_id": "T-001",
      "reply_body": "已补充空值校验并补齐单元测试验证通过。"
    }
  ]
}
```

5. **执行标记已解决**：

```bash
code-swarm-review resolve-comments \
  --comments <run_dir>/comments.json \
  --decisions <run_dir>/triage.json \
  --resolutions <run_dir>/resolutions.json \
  --repo-root <repo-root>
```

可选参数：`--provider <name>`、`--out <path>`（默认写入 `<run_dir>/resolve-result.json`）。核对标准输出的 `resolved_count`、`skipped_count`、`degraded_count`，并向用户输出最终闭环汇报（已赞已改已解决清单、已踩跳过清单、未解决或降级条目）。

## 速查表

| 步骤 | 命令 / 动作 | 产物 / 结果 |
| --- | --- | --- |
| 1. 拉取意见 | `code-swarm-review fetch-comments --pr <ref> --repo-root <root>` | `<run_dir>/comments.json` |
| 2. 分诊确认 | 读码评估 → 展示中文分诊表 → 等待用户确认 | `<run_dir>/triage.json` |
| 3. 回写赞/踩 | `code-swarm-review apply-reactions --comments ... --decisions ... --repo-root <root>` | `<run_dir>/reactions.json`（支持内网降级） |
| 4a. 修复验证 | 仅修改 `vote == "up"` 代码 → 运行测试验证 → 确认提交/推送 | 本地代码修复与验证证据 |
| 4b. 标记解决 | `code-swarm-review resolve-comments --comments ... --decisions ... --resolutions ... --repo-root <root>` | `<run_dir>/resolve-result.json`（fail-closed 护栏） |

运行 `code-swarm-review <subcommand> --help` 查看完整参数说明。

## 硬性禁令

- **严禁**直接执行 `gh pr view`、`gh pr checkout`、`gh api` 或手写 GraphQL mutation——一律通过 `code-swarm-review`。
- **严禁**跳过 Step 2 人工确认分诊清单就直接回写 👍/👎、改代码或 resolve（即使用户催促发版时间紧，也必须先给出分诊表获确认）。
- **严禁**修改任何 `vote == "down"` 意见对应的代码，或试图将 `vote == "down"` / 未表态条目写入 `resolutions.json`。
- **严禁**在代码修复尚未通过测试验证前执行 `resolve-comments`。
- **严禁**在未获用户明确授权时静默执行 `git push`。
- **严禁**将 `swarm-review` 的 `P0` 意见当成“点踩即可作者自消”；`P0` 仅可通过真实修复或非作者审阅者显式异议关闭。

## 必须拒绝的常见借口

| 借口 | 事实 |
| --- | --- |
| “直接跑 `gh api` / `gh pr checkout` 比走 `code-swarm-review` 更快。” | 会破坏内网 `SCMAdapter` 解耦、跨仓库 URL 校验、能力降级以及 fail-closed 护栏，且违反 `ARCH-004`。 |
| “用户说马上发版别停下来问，我直接全自动分诊改完 push 吧。” | 误点踩真实缺陷或误改架构代码的返工成本远高于一次确认；半自动分诊门禁要求先展示清单获确认，且默认禁止擅自 `git push`。 |
| “这条意见虽然点踩了，为了赶紧合并顺手一起改了/一起 resolve 了吧。” | 点踩即明确拒绝采纳：既不能自相矛盾地修改代码，也不能擅自关闭审阅者未决分歧。`resolve-comments` 也会以 `not_upvoted` 硬拦截。 |
| “测试跑太慢了，代码改完先 resolve 全部线程再慢慢跑测试。” | 未经验证的修复可能存在回归或编译错误；提前 resolve 会造成状态失真并触发误合并。必须先验证通过再 resolve。 |
| “内网平台不支持表情反应或 resolve，这个 Skill 没法用。” | `apply-reactions` 与 `resolve-comments` 已内置能力降级，会自动回退为线程回复或顶层 PR 评论并记录 `degraded_count`。 |

## 红旗信号 — 立即停手并纠偏

- 准备在终端执行任何 `gh` 命令来拉取评论、点表情或 resolve 线程
- 尚未向用户展示分诊表并获得确认，就准备运行 `apply-reactions` 或修改源码
- 准备修改 `vote == "down"` 条目对应的代码，或将其放入 `resolutions.json`
- 尚未运行测试验证修复结果，就准备运行 `resolve-comments`
- 尚未征得用户确认，就准备执行 `git push`
