# Intranet SCM Adapter Guide

`code-swarm-review` isolates every Git-hosting API behind [`SCMAdapter`](../core/scm/base.py). Core review slicing, scoring, rendering, and daily feedback learning never depend on a specific Git host, allowing internal intranet Git platforms to integrate cleanly.

## 1. Two Integration Modes

Every adapter class must subclass `SCMAdapter` and implement:

```python
def __init__(self, repo_root: str, options: dict[str, Any] | None = None) -> None: ...
```

### Mode A: Zero-Fork External Plugin (Recommended)

Implement your adapter in an internal Python package installed on `PYTHONPATH`, and point the target repository's `.csr/config.json` at `module:ClassName`:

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

`core.scm.load_adapter(scm_config, repo_root)` imports `internal_csr_adapter.client`, verifies `issubclass(cls, SCMAdapter)`, and instantiates `cls(repo_root=repo_root, options=scm_config.options)`.

### Mode B: In-Repo Adapter

1. Copy [`core/scm/intranet_template.py`](../core/scm/intranet_template.py) to `core/scm/<company>.py`.
2. Implement all `SCMAdapter` methods and raise `SCMError` on transport/API failures.
3. Either register the provider at startup via `register_provider("<company>", "core.scm.<company>:<Class>")` or set `"plugin_module": "core.scm.<company>:<Class>"` in `.csr/config.json`.

## 2. Capability Degradation Matrix

Adapters declare their platform features via `SCMCapabilities`:

| Capability Flag | Behavior when `True` | Degradation when `False` |
|---|---|---|
| `supports_inline_comments` | Posts line-level comments via `post_inline_comments` and reads `list_review_threads` | `post_inline_comments` / renderer folds inline findings into a grouped top-level comment preserving `<!-- csr:finding ... -->`; authors dismiss via `dismiss <ID>: <reason>` |
| `supports_suggestions` | Uses platform-native `suggestion` code blocks | Falls back to standard fenced code blocks |
| `supports_reactions` | Harvests `+1`/`-1` actor reactions on comments | Relies on `dismiss <ID>: <reason>` replies and commit-diff adoption checks |
| `supports_thread_resolution` | Uses thread resolved/outdated state during sync | Relies on replies, commit diffs, and `<!-- csr:state ... -->` history |
| `supports_comment_edit` | Updates summary/outside-diff comments in place via `existing_comment_id` | `post_pr_comment` posts a new comment each round; state sync reads the latest `<!-- csr:state ... -->` comment |
| `supports_approve` | Calls `approve_pr` when score reaches `5/5` and policy allows | Skips `approve_pr` cleanly while still publishing the `5/5` merge-ready verdict |

## 3. Verifying Your Adapter with `SCMAdapterContractMixin`

Reuse [`SCMAdapterContractMixin`](../tests/test_scm_contract.py) to verify PR metadata normalization, head fetch + diff ranges, comment fingerprint round-trips, merged PR date-window filtering, and capability degradation:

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

Run the contract suite:

```bash
python3 -m unittest path/to/test_intranet_adapter.py -v
```
