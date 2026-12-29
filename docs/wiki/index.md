<!-- 由 python3 scripts/wiki_index.py --write 自动生成，勿手改；不收录日期与统计数以消除合并冲突 -->

# code-swarm-review 项目知识索引

## 架构与治理

- [架构分层与机器守卫](./architecture-and-guards.md)：方案选型、L0–L4 五层单向 DAG、基线安全边界、可插拔 SCM 适配与 ARCH-001–008 守卫棘轮

## 审查管线

- [PR 检视意见分诊、表态与定向修复](./pr-comment-resolution.md)：Skill 3（pr-comment-resolver）半自动分诊与无头全自主模式（autonomous_triage=true）、SCM 写回契约、fail-closed 护栏与内网能力降级
- [审查管线、Worktree 与图耦合切片](./review-pipeline-and-slicing.md)：Skill 1 四阶段管线、临时 Git Worktree 隔离、图耦合切片硬边界与 Pass 1/2 职责隔离

## 收敛与门禁

- [收敛机制、确定性评分与渲染降级](./convergence-scoring-and-rendering.md)：增量范围锁、分级异议权限、strictness 1–3 与 1–5 确定性评分、auto_approve 护栏及结构化降级渲染

## 反馈与记忆

- [跨 PR 反馈记忆与自动规则演化](./feedback-memory-and-rules.md)：Skill 2 每日同步流、防 squash/rebase 污染采纳判定、幂等计数、P0 永不抑制与 auto-rules 保护

## 工程与门禁

- [本地验证、双钩子与 CI 门禁](./verification-and-ci.md)：check.py / verify.py 验证体系、verify-pass-tree 印章、确定性属性测试、双钩子与 3 分钟 CI 预算

## 常青契约与操作手册

- [内网 SCM 适配器指南](../intranet-adapter-guide.md)：SCMAdapter 零 Fork 插件与内网适配、能力降级矩阵及契约测试接入
- [项目总览与配置参考](../../README.md)：架构总览、安装方式、.csr/config.json 字段参考与日常调度示例
- [Swarm Review Skill 契约](../../skills/csr-swarm-review/SKILL.md)：两阶段强收敛 PR 审查执行流水线与硬禁止条款
- [Review Feedback Sync Skill 契约](../../skills/csr-review-feedback-sync/SKILL.md)：每日合并 PR 反馈采集、分类与噪声记忆更新契约
- [PR Comment Resolver Skill 契约](../../skills/csr-pr-comment-resolver/SKILL.md)：PR 检视意见半自动分诊、点赞/点踩、定向修复与标记已解决契约
