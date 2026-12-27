# 内网 SCM 适配器开发指南

`code-swarm-review` 将所有 Git 托管平台 API 严格隔离在 [`SCMAdapter`](../core/scm/base.py) 之后。核心审查切片、评分、渲染与每日反馈自学习引擎不依赖任何具体代码托管平台，使内网自建或私有化部署的 Git 平台可以零侵入接入。

## 1. 两种接入模式

所有适配器类均须继承 `SCMAdapter`，并实现如下构造函数签名：

```python
def __init__(self, repo_root: str, options: dict[str, Any] | None = None) -> None: ...
```

### 模式 A：零 Fork 外部插件模式（推荐）

在企业内部独立的 Python 包中实现适配器并安装到 `PYTHONPATH`，然后在被审查仓库的 `.csr/config.json` 中通过 `module:ClassName` 指定插件类：

```json
{
  "scm": {
    "provider": "intranet",
    "plugin_module": "internal_csr_adapter.client:IntranetAdapter",
    "options": {
      "base_url": "https://git.internal.example",
      "token_env": "INTRANET_GIT_TOKEN"
    }
  }
}
```

`core.scm.load_adapter(scm_config, repo_root)` 会动态导入 `internal_csr_adapter.client`，校验 `issubclass(cls, SCMAdapter)`，并调用 `cls(repo_root=repo_root, options=scm_config.options)` 完成实例化。

### 模式 B：仓内适配器模式

1. 复制 [`core/scm/intranet_template.py`](../core/scm/intranet_template.py) 为 `core/scm/<company>.py`。
2. 实现 `SCMAdapter` 定义的全部抽象方法，并在网络传输或平台 API 调用失败时抛出 `SCMError`。
3. 在启动时调用 `register_provider("<company>", "core.scm.<company>:<Class>")` 注册提供方，或在 `.csr/config.json` 中设置 `"plugin_module": "core.scm.<company>:<Class>"`。

## 2. 平台能力降级矩阵

适配器通过返回 `SCMCapabilities` 声明所在平台支持的特性，系统会按以下矩阵自动完成优雅降级：

| 能力开关 | 为 `True` 时的行为 | 为 `False` 时的降级行为 |
|---|---|---|
| `supports_inline_comments` | 通过 `post_inline_comments` 发布行内评论，通过 `list_review_threads` / `reply_review_thread` 读写审阅线程 | `post_inline_comments` / 渲染器将行内发现按文件与行号折叠进顶层总结评论，同时完整保留 `<!-- csr:finding ... -->` 指纹；`pr-comment-resolver` 自动降级走顶层评论读取与 `post_pr_comment` 回复 |
| `supports_suggestions` | 使用平台原生的 `suggestion` 代码建议块 | 降级为标准的普通围栏代码块（不带语言标记） |
| `supports_reactions` | 读取评论上的 `+1`/`-1` 表情反应，并支持通过 `add_comment_reaction` 写入 `+1`/`-1` | 反馈同步退化为依赖 `dismiss <ID>: <reason>` 与提交 diff；`apply-reactions` 自动降级为线程回复或顶层评论记录 `[👍 采纳]`/`[👎 不采纳]` |
| `supports_thread_resolution` | 读取线程 resolved/outdated 状态，并支持通过 `resolve_review_thread` 标记已解决（`resolve-comments` 及启用 `auto_resolve_addressed: true` 时的 `publish` 均复用该接口） | 审查同步退化为依赖回复、diff 与 `<!-- csr:state ... -->`；`resolve-comments` 自动降级为发布已修复说明回复 |
| `supports_comment_edit` | 通过 `existing_comment_id` 原地更新顶层总结与 Outside-Diff 评论 | `post_pr_comment` 每轮发布新的顶层评论；状态同步自动读取最新的 `<!-- csr:state ... -->` 评论 |
| `supports_approve` | 当评分达到 `5/5` 且满足全部策略护栏时调用 `approve_pr`（若适配器覆盖了 `get_viewer_login` 且认证用户为 PR 作者本人，将优雅跳过并记录 `skipped_self_pr`） | 干净跳过 `approve_pr`，但仍正常发布 `5/5` 可合并结论 |

> **可选与写回方法向后兼容**：`get_viewer_login()`（默认返回 `None`）以及写回方法 `add_comment_reaction`、`reply_review_thread`、`resolve_review_thread`（默认抛出 `SCMError`）均在 `SCMAdapter` 基类中提供了非抽象默认实现，现有仅实现原 9 个抽象方法的零 Fork 内网插件无需立即改动即可继续运行；如需支持自审预检、`auto_resolve_addressed` 或 `pr-comment-resolver` 原生点赞/点踩、线程回复与 resolve，按能力开关覆写对应方法即可。

复用 [`SCMAdapterContractMixin`](../tests/test_scm_contract.py) 验证 PR 元数据归一化、head 拉取与区间 diff、评论指纹往返解析、已合并 PR 日期窗口过滤、写回反应/回复/线程 resolve 以及平台能力降级：

```python
import unittest
from core.models import SCMCapabilities
from tests.test_scm_contract import SCMAdapterContractMixin
from internal_csr_adapter.client import IntranetAdapter


class TestIntranetAdapterContract(SCMAdapterContractMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = "/path/to/fixture/repo"
        self.pr_ref = "42"
        self.range_base_sha = "<base_sha>"
        self.range_head_sha = "<head_sha>"
        self.target_branch = "main"
        self.since_iso = "2026-12-24T00:00:00Z"
        self.until_iso = "2026-12-24T23:59:59Z"
        self.expected_merged_pr_ids = {"40"}
        self.adapter = IntranetAdapter(
            repo_root=self.repo_root,
            options={"base_url": "https://git.internal.example"},
        )
```

运行契约测试套件：

```bash
python3 -m unittest path/to/test_intranet_adapter.py -v
```
