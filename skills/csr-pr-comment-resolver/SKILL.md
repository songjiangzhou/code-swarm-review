---
name: csr-pr-comment-resolver
description: Use when 需要针对给定 PR ID 或 PR 链接处理代码检视意见、逐条评估分诊、对不采纳项发送显式文字驳回、仅修复采纳的意见并在验证后将已修复线程标记为已解决（包括使用内网 Git 平台的仓库）时使用。
---

# PR Comment Resolver（PR 检视意见分诊、文本驳回与定向修复）

基于 `code-swarm-review` CLI（`fetch-comments`、`dismiss-comments`、`resolve-comments`）编排的 PR 检视意见处理工作流：拉取未解决检视意见 → AI 读码评估并呈报分诊清单待用户确认 → 仅存在 `down` 驳回项时通过 `dismiss-comments` 发送显式文本驳回（不发送任何表情反应，也不对 `up` 项刷冗余回复）→ 仅针对 `up` 修改代码并验证 → 确认提交/推送后仅将已修复的 `up` 线程标记为已解决。当且仅当上游无头编排器在阶段契约中显式声明 `autonomous_triage=true` 时，切换为无头全自主模式，在保留全部 fail-closed 安全红线的前提下自动完成分诊审计报告、文本驳回、修复验证与产物交接。

**违反规则字面要求即等同于违反规则精神。**

## 语言要求

- **全程使用简体中文**：在整个流程中，与用户的**一切问答、分诊清单、评估理由、验证汇报与最终总结**，以及写入 `triage.json` 的 `reason` 和回复审阅者的说明，**必须默认使用简体中文**（除非用户明确要求其他语言）。
- **保持机器协议字段原格式**：CLI 命令与参数、代码标识符、文件路径、JSON 键名（`item_id`、`vote`、`reason`、`reply_body`、`decisions`、`resolved`）、协议枚举值（`up`、`down`、`P0`/`P1`/`P2`、`dismiss <ID>: <reason>`）以及阶段契约与交接字段（`autonomous_triage=true`、`needs_human`、`triage-report-r<N>.md`、`csr_post_push_resolve`）保持原格式，不得翻译。

## 核心架构约束

- **SCM 平台解耦**：一切拉取检视意见、发送驳回回复、回复线程与标记线程已解决操作，**必须**通过 `code-swarm-review`（`SCMAdapter`）完成。严禁直接执行 `gh pr view`、`gh pr checkout`、`gh api` 或手写 GraphQL mutation。
- **半自动分诊门禁（默认交互模式，先确认、后驳回与改码）**：在默认交互模式下，AI 先阅读源码上下文并输出逐条分诊建议（建议 `up` 修改或 `down` 不改及一句话理由），**必须等待用户明确确认或调整清单后**，才能执行 `dismiss-comments`、修改代码或执行 `resolve-comments`。即使用户催促“时间紧直接全干完”或“快点直接改完”，在未给出最终确认的逐条裁决前也不得跳过分诊确认步骤（除非用户已明确逐条指定每条意见的 `up`/`down` 结论）。
- **无头全自主模式（仅限编排器显式声明 `autonomous_triage=true` 触发）**：**仅当**上游无头编排器（如 `software-factory`）在其阶段契约中显式声明 `autonomous_triage=true` 时激活；任何交互式口头催促都**严禁**触发该模式。激活后跳过 Step 2 的人工交互暂停：AI 读取源码逐条评估，先产出审计报告（`triage-report-r<N>.md` 或编排器指定路径）与 `<run_dir>/triage.json`，仅当存在 `vote == "down"` 条目时执行 Step 3（`dismiss-comments`），再执行 Step 4（仅修复 `vote == "up"` 条目、验证并写出 `<run_dir>/resolutions.json`）。无头模式下仍严格保留全部安全红线：`P0` 不可由 PR 作者自消；`vote == "down"` 严禁修改代码或写入 `resolutions.json`；严禁在无头模式下执行 `git commit` 或 `git push`；若编排器负责推送后统一标记已解决（如 `csr_post_push_resolve`），须向编排器移交 `comments`/`decisions`/`resolutions` 路径而非提前调用 `resolve-comments`；遇到真实需求歧义或无法自证消解的 `P0` 误报争议时，必须立即停手并返回 `needs_human` 升级处理。
- **严格区分 `up` 与 `down`**：仅对最终确认为 `vote: "up"` 的检视意见修改代码；所有 `vote: "down"` 的意见严禁修改代码，也严禁标记为已解决。`resolve-comments` 在核心层强制执行 fail-closed 护栏——一旦 `--resolutions` 中混入 `down`、未表态或未知 `item_id`，命令将在任何远程写操作前直接报错中止。
- **先验证后解决、默认不擅自推送**：必须先完成代码修改并通过受影响测试/检查验证；在提交或推送到 PR 分支前须向用户展示改动与验证结果并征得确认（默认绝不静默执行 `git push`），随后才对已实际修复并验证通过的 `up` 线程执行 `resolve-comments`。
- **无表情纯文本驳回与能力降级**：本工作流**严禁**发送任何 `+1`/`-1` 表情反应，也不对 `vote == "up"` 条目刷额外回复；仅当存在 `vote == "down"` 驳回项时调用 `dismiss-comments` 发送显式文本驳回回复（对 `swarm-review` 评论自动使用 `dismiss <ID>: <reason>` 格式）。能力降级按子命令区分：`dismiss-comments` 仅在 `supports_inline_comments=False`（或条目无线程/属于共享评论）时降级为顶层 PR 评论并计入 `degraded_count`（`supports_thread_resolution=False` 时仍在原线程内回复，不触发驳回降级）；`resolve-comments` 在 `supports_thread_resolution=False`（或条目无线程）时降级为仅发修复说明并计入 `degraded_count`（支持行内评论且有线程时回复到原线程，否则发顶层 PR 评论）。`P0` 意见受分级异议规则约束，作者不可自消。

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
- `capabilities`（`supports_thread_resolution`、`supports_inline_comments`）
- `items`（每条含 `item_id` 如 `T-001`、`kind`、`thread_id`、`comment_id`、`file`、`start_line`、`line`、`author_login`、`body`、`replies`、`csr_finding`）

若 `items` 为空，直接用简体中文告知用户该 PR 当前没有待处理的未解决检视意见并结束流程。同时核对本地仓库当前分支是否与 `pr_info.head_branch` 一致（若不一致，在展示分诊清单时一并提醒用户确认切换分支）。

### Step 2：读码评估与分诊决策（默认人工确认 / `autonomous_triage=true` 全自主）

#### 默认交互模式（人工确认，不可跳过）

1. 逐条打开 `items` 涉及的本地源码文件与上下文，按最小改动与 YAGNI 原则核实每条检视意见是否真实有效：
   - 存在真实缺陷、边界遗漏或明确契约/安全隐患 → 建议 `up`（采纳修改）
   - 属于过设计（无真实故障路径的过度抽象、假设性未来扩展、超出当前 PR 范围的重构/拆层）、误报、已有上游守卫或无需采纳的风格噪声 → 建议 `down`（不改驳回）
2. 向用户输出精简中文分诊表，包含以下列：
   - `item_id`、`文件:行号`、`来源/级别`、`意见摘要`、`建议裁决（up 修改 / down 驳回）`、`评估理由`
3. **明确暂停等待用户确认**（用户可整体同意或微调任意条目的 `up`/`down` 及驳回回复说明）。
4. 收到用户确认后，按用户最终裁决写出 `<run_dir>/triage.json`（位于 `comments.json` 同目录）：

#### 无头全自主分支（仅 `autonomous_triage=true`）

1. 逐条打开 `items` 涉及的本地源码文件与上下文，按上述最小改动与 YAGNI 原则完成评估；**反过设计收口口径**：对非阻塞 `P2` 以及落入 `Non-Goals`、缺乏具体反例的 YAGNI 假想防御/扩展建议优先判 `down`（仅对确凿低成本 Bug 或明确减法精简建议判 `up`，避免把干净 PR 改臃肿）。
2. **安全升级门禁（fail-closed）**：若任何条目存在真实需求歧义，或属于无法通过真实修复消除且作者不可自消的 `P0` 误报争议，**严禁**盲猜实现或对 `P0` 驳回自消，必须立即中止并向编排器返回 `needs_human`。
3. **产出审计报告与分诊清单**：先写出完整中文审计报告（`triage-report-r<N>.md` 或编排器指定路径），包含逐条分诊表与评估依据；随后无需等待人工确认，直接按同一裁决写出 `<run_dir>/triage.json`。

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
      "reply_body": "dismiss F-002: 团队现有命名规范允许该写法，为保持一致暂不修改。"
    }
  ]
}
```

字段约束：`vote` 仅允许 `"up"` 或 `"down"`；`reply_body` 为可选字段（用于 `down` 项定制驳回文本；若省略，CLI 自动以 `reason` 生成 `dismiss <ID>: <reason>` 或纯文本驳回回复）。

### Step 3：对 `down` 项发送文本驳回（`dismiss-comments`，仅存在 `down` 项时调用）

若 `triage.json` 中存在至少一条 `vote == "down"` 的条目，执行：

```bash
code-swarm-review dismiss-comments \
  --comments <run_dir>/comments.json \
  --decisions <run_dir>/triage.json \
  --repo-root <repo-root>
```

可选参数：`--provider <name>`、`--out <path>`（默认写入 `<run_dir>/dismiss-result.json`）。核对标准输出的 `dismissed_count`、`skipped_up_count` 与 `degraded_count`。若全部条目均为 `up`，跳过本步骤即可。

### Step 4：定向修复 `up` 项、验证并标记已解决（`resolve-comments`）

1. **仅修改 `vote == "up"` 的条目**：逐条落实代码修复与对应单测；**严禁**改动任何 `vote == "down"` 意见指向的代码。
2. **运行验证**：执行受影响的单元测试、静态检查或项目标准检查命令，确认全部通过并读取实际输出（不得跳过验证或凭推测宣称通过）。
3. **汇报改动与提交/推送交接**：向用户或编排器展示修改文件清单、`git diff` 摘要与测试通过证据。
   - **默认交互模式**：**默认不自动执行 `git push`**；等待用户确认后再执行 `git commit` / `git push`（或由用户自行推送）。
   - **无头全自主模式（`autonomous_triage=true`）**：**严禁**执行 `git commit` 或 `git push`；工作区改动留待上游编排器统一提交与推送。
   - 若某条 `up` 意见因冲突或阻塞未能完成修复，**不得**将其列入 `resolutions.json`，须如实说明原因（无头模式下若影响交付须返回 `needs_human`）。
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

5. **执行标记已解决（或编排器推送后交接）**：

   - **默认交互模式**：在修改通过验证且提交/推送确认后执行：

```bash
code-swarm-review resolve-comments \
  --comments <run_dir>/comments.json \
  --decisions <run_dir>/triage.json \
  --resolutions <run_dir>/resolutions.json \
  --repo-root <repo-root>
```

   - **无头全自主模式（`autonomous_triage=true`）**：仅在验证全部通过后按编排器契约执行或移交——若编排器启用推送后统一解决（如 `csr_post_push_resolve`），**不得**在推送前调用 `resolve-comments`，而应向编排器交付 `comments`（`<run_dir>/comments.json`）、`decisions`（`<run_dir>/triage.json`）与 `resolutions`（`<run_dir>/resolutions.json`）产物路径，由编排器在推送后统一执行；否则仅在验证通过且编排器明确要求由本步骤执行时调用上述 `resolve-comments` 命令。

可选参数：`--provider <name>`、`--out <path>`（默认写入 `<run_dir>/resolve-result.json`）。核对标准输出的 `resolved_count`、`skipped_count`、`degraded_count`，并向用户输出最终闭环汇报（已采纳修复并解决清单、已文本驳回跳过清单、未解决或降级条目）。

## 速查表

| 步骤 | 命令 / 动作 | 产物 / 结果 |
| --- | --- | --- |
| 1. 拉取意见 | `code-swarm-review fetch-comments --pr <ref> --repo-root <root>` | `<run_dir>/comments.json` |
| 2. 分诊决策 | 默认交互：读码评估 → 中文分诊表 → 等确认；`autonomous_triage=true`：读码评估 → 审计报告 → 直接落盘 | `<run_dir>/triage.json`（无头模式另含 `triage-report-r<N>.md`） |
| 3. 驳回回复 | 仅存在 `down` 项时执行 `code-swarm-review dismiss-comments --comments ... --decisions ... --repo-root <root>` | `<run_dir>/dismiss-result.json`（仅发文本驳回，无表情） |
| 4a. 修复验证 | 仅修改 `vote == "up"` 代码 → 测试验证 → 交互确认提交/推送（无头严禁 `git commit`/`git push`） | 本地代码修复、验证证据与 `<run_dir>/resolutions.json` |
| 4b. 标记解决 | `code-swarm-review resolve-comments --comments ... --decisions ... --resolutions ... --repo-root <root>`（`csr_post_push_resolve` 时由编排器推送后执行） | `<run_dir>/resolve-result.json`（fail-closed 护栏） |

运行 `code-swarm-review <subcommand> --help` 查看完整参数说明。

## 硬性禁令

- **严禁**直接执行 `gh pr view`、`gh pr checkout`、`gh api` 或手写 GraphQL mutation——一律通过 `code-swarm-review`。
- **严禁**发送任何 `+1`/`-1` 表情反应，也**严禁**对 `vote == "up"` 项刷冗余评论。
- **严禁**在未获用户明确逐条裁决前跳过 Step 2 人工确认分诊清单就直接调用 `dismiss-comments`、改代码或 resolve（即使用户交互口头催促发版时间紧，也必须先给出分诊表获确认）；**仅当**上游无头编排器在阶段契约中显式声明 `autonomous_triage=true` 时，才可跳过交互暂停并在产出审计报告后继续。
- **严禁**修改任何 `vote == "down"` 意见对应的代码，或试图将 `vote == "down"` / 未表态条目写入 `resolutions.json`。
- **严禁**在代码修复尚未通过测试验证前执行 `resolve-comments`。
- **严禁**在默认交互模式未获授权时静默执行 `git push`，也**严禁**在 `autonomous_triage=true` 无头模式下执行 `git commit` 或 `git push`，或在编排器声明 `csr_post_push_resolve` 时于推送前提前调用 `resolve-comments`。
- **严禁**在 `autonomous_triage=true` 无头模式下省略审计报告（`triage-report-r<N>.md`），或将 `swarm-review` 的 `P0` 意见当成“驳回即可作者自消”；遇到真实需求歧义或不可自消的 `P0` 误报争议时，必须停手并返回 `needs_human`。

## 必须拒绝的常见借口

| 借口 | 事实 |
| --- | --- |
| “直接跑 `gh api` / `gh pr checkout` 比走 `code-swarm-review` 更快。” | 会破坏内网 `SCMAdapter` 解耦、跨仓库 URL 校验、能力降级以及 fail-closed 护栏，且违反 `ARCH-004`。 |
| “用户说马上发版别停下来问，我直接全自动分诊改完 push 吧。” | 误驳回真实缺陷或误改架构代码的返工成本远高于一次确认；交互式口头催促必须拒绝，半自动分诊门禁要求先获确认且默认禁止擅自 `git push`；只有编排器阶段契约显式声明 `autonomous_triage=true` 才可启用无头全自主模式。 |
| “当前是 `autonomous_triage=true` 无头模式，碰到 `P0` 误报或需求歧义我也自己猜着改或发 dismiss 消掉吧。” | 无头全自主不等于绕过安全红线。`P0` 不可由作者自消，真实需求歧义不可盲猜；遇到此类情况必须立即停手并返回 `needs_human`。 |
| “这条意见虽然判了 `down`，为了赶紧合并顺手一起改了/一起 resolve 了吧。” | `down` 即明确拒绝采纳：既不能自相矛盾地修改代码，也不能擅自关闭审阅者未决分歧。`resolve-comments` 也会以 `not_upvoted` 硬拦截。 |
| “测试跑太慢了，代码改完先 resolve 全部线程再慢慢跑测试。” | 未经验证的修复可能存在回归或编译错误；提前 resolve 会造成状态失真并触发误合并。必须先验证通过再 resolve。 |
| “内网平台不支持行内回复或 resolve，这个 Skill 没法用。” | `dismiss-comments` 与 `resolve-comments` 已内置能力降级，会自动回退为顶层 PR 评论并记录 `degraded_count`。 |

## 红旗信号 — 立即停手并纠偏

- 准备在终端执行任何 `gh` 命令来拉取评论、发回复或 resolve 线程
- 尚未向用户展示分诊表并获得确认（且上游编排器未在阶段契约中显式声明 `autonomous_triage=true`），就准备运行 `dismiss-comments` 或修改源码
- 处于 `autonomous_triage=true` 无头模式却准备省略 `triage-report-r<N>.md` 审计报告，或准备执行 `git commit` / `git push`（或在 `csr_post_push_resolve` 移交模式下提前调用 `resolve-comments`）
- 遇到 `P0` 误报争议或真实需求歧义时，准备自行对 `P0` 发 dismiss 消噪或盲猜实现，而不是停手返回 `needs_human`
- 准备修改 `vote == "down"` 条目对应的代码，或将其放入 `resolutions.json`
- 尚未运行测试验证修复结果，就准备运行 `resolve-comments`
- 尚未征得用户确认，就准备执行 `git push`
