# Code Swarm Review Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a two-skill, `codebase-memory-mcp`-backed, strictly converging AI code review system (`swarm-review` + `review-feedback-sync`) powered by a zero-dependency Python 3 deterministic core and a pluggable `SCMAdapter` supporting GitHub out of the box and secondary development for intranet Git platforms.

**Architecture:** Two focused skills (`skills/swarm-review` and `skills/review-feedback-sync`) orchestrate agent reasoning (`codebase-memory-mcp` detective queries, Pass 1 parallel slice subagents, Pass 2 filter-only adversarial falsification, and daily reply-intent classification), while a Python 3 standard-library CLI (`core/`) enforces hard slicing bounds (`<= 10` files, `< 500` diff lines), temporary `git worktree` checkouts, base-branch policy hardening, tiered online dismissal authority, deterministic `0–5` scoring, Greptile-style rendering with HTML fingerprints, cross-PR noise memory, and SCM decoupling.

**Tech Stack:** Python 3.10+ (standard library only, tested with `python3 -m unittest`), Git CLI, GitHub CLI (`gh` REST + GraphQL), `codebase-memory-mcp`, Markdown Skills (`SKILL.md`).

**Spec:** `docs/superpowers/specs/2026-12-24-code-swarm-review-design.md`

---

## Global Constraints

- Python 3.10+ standard library ONLY in `core/` (zero third-party `pip` dependencies).
- Hard slicing invariants: every slice MUST have `len(slice.files) <= 10` AND `slice.diff_lines < 500` (added `+` plus deleted `-` lines).
- Pass 2 MUST be strictly filter-only: it may only `CONFIRMED` (with optional severity adjustment) or `REJECTED` candidates emitted by Pass 1, plus re-verify prior open findings—never invent new findings.
- Base-branch security: during `swarm-review`, `.csr/config.json`, `.csr/rules.md`, and `.csr/noise-memory.json` MUST be read from `pr.base_sha` (`git show <base_sha>:.csr/...`), never from the PR head branch.
- P0 never-suppress guard: `P0` defect categories MUST NEVER be promoted to `suppressed` in `.csr/noise-memory.json`, and PR authors MUST NOT self-dismiss a `P0` finding into an auto-approved `5/5`.
- SCM decoupling: `skills/*/SKILL.md`, `slicer.py`, `state.py`, `scoring.py`, `renderer.py`, and `memory.py` MUST NOT contain `gh` commands or GitHub-specific API logic; all Git-hosting calls go through `core/scm/base.py:SCMAdapter`.
- Bundled scripts MUST be invoked via explicit interpreter (`python3 -m core.cli ...`), never bare executable paths.

## Review Focus

1. **Base-branch tampering & missing config**: A PR modifies `.csr/config.json` to set `auto_approve.enabled: true` or weaken `exclude_paths`, OR a repo has no `.csr/` directory yet -> `load_config` must read exclusively from `base_sha` and fall back cleanly to safe defaults. *(Pinned in Task 1)*
2. **Dirty working tree & crashed prior worktree**: Local `HEAD == pr.head_sha` but has uncommitted user edits, OR a previous crashed review left `.csr/worktrees/pr-<id>-...` behind -> `prepare_checkout` must never touch dirty user edits (create a temp worktree instead) and must prune/recreate stale worktrees cleanly. *(Pinned in Task 4)*
3. **Oversized single file, binaries, renames, empty diff**: A PR adds a 700-line single file (no `file_outlines` available), modifies binaries, or contains only ignored files -> `build_slices` must still strictly satisfy `< 500` diff lines per slice without crashing or producing empty slices. *(Pinned in Task 5)*
4. **Gate bypasses & Pass 2 hallucinations**: Author clicks 👎 on a `P0`, silently resolves a `P1` thread with no reply, renames a file out of `exclude_paths`, or Pass 2 emits a brand-new `temp_id` not in Pass 1 -> `state.py` and `scoring.py` must block `auto_approve`, keep `P1` open, catch both rename sides, and reject invented Pass 2 findings. *(Pinned in Task 6)*
5. **Skill 2 idempotency, squash/rebase force-push, and human rules preservation**: Daily cron runs twice for the same date, `reviewed_commit` was force-pushed away, or `.csr/rules.md` lacks `<!-- csr:auto-rules -->` markers -> `memory.py` must not double-count, must fall back to final PR diff hunk comparison, and must preserve all human-written rules intact. *(Pinned in Task 8)*

---

## File Structure

| File | Responsibility |
|---|---|
| `.gitignore` | Ignore `.csr/worktrees/`, `.csr/runs/`, `.csr/feedback/`, `.csr/reports/`, `__pycache__/` |
| `core/models.py` | Typed dataclasses and JSON dict codecs for all domain objects |
| `core/config.py` | `.csr/config.json` loader with base-branch `git show` isolation and safe defaults |
| `core/scm/base.py` | `SCMAdapter` ABC and `SCMCapabilities` |
| `core/scm/__init__.py` | Built-in provider registry and dynamic `importlib` plugin loader |
| `core/scm/github.py` | GitHub `SCMAdapter` using `gh` CLI (REST + GraphQL) |
| `core/scm/intranet_template.py` | Copy-and-implement skeleton for internal Git platforms |
| `docs/intranet-adapter-guide.md` | Secondary development guide + contract test instructions |
| `core/worktree.py` | In-place vs temporary `git worktree` checkout & cleanup lifecycle |
| `core/slicer.py` | Unified diff parser + graph-aware deterministic slicer (`<= 10` files, `< 500` lines) |
| `core/fingerprints.py` | Stable `sha256` finding fingerprints, `<!-- csr:state/finding -->` codecs, `dismiss` command parser |
| `core/state.py` | Online thread/comment sync, tiered dismissal authority, Pass 1 dedup, Pass 2 filter-only validation |
| `core/scoring.py` | Deterministic `0–5` confidence scorer and `auto_approve` policy gate |
| `core/renderer.py` | Greptile 2026 Markdown renderer, HTML fingerprint codec, capability degradation |
| `core/memory.py` | `.csr/noise-memory.json` & `.csr/rules.md` idempotent updater, P0 guard, daily digest |
| `core/cli.py` | Unified `python3 -m core.cli` subcommands bridging skills and deterministic core |
| `skills/swarm-review/SKILL.md` | Skill 1 workflow + subagent prompt templates (`prompts/pass1-*.md`, `prompts/pass2-*.md`) |
| `skills/review-feedback-sync/SKILL.md` | Skill 2 daily feedback-mining workflow + classification prompt template |
| `README.md` | Setup, `codebase-memory-mcp` prerequisites, symlink install, and cron usage |

---

### Task 1: Repository Initialization, Domain Models & Base-Branch Config Loader

**Files:**
- Create: `.gitignore`
- Create: `core/__init__.py`
- Create: `core/models.py`
- Create: `core/config.py`
- Test: `tests/test_models_config.py`

**Interfaces:**
- Consumes: none
- Produces:
  - `core/models.py`: dataclasses `SCMCapabilities`, `PRInfo`, `Reaction`, `PRComment`, `ReviewThread`, `InlineComment`, `DiffHunk`, `FileDiff`, `Slice`, `SliceManifest`, `Pass1Finding`, `Pass2Verdict`, `TrackedFinding`, `ReviewState`, `ScoreResult`, `AutoApproveDecision`, `FeedbackRecord`, `MemoryPattern`, `NoiseMemory`, plus `to_dict()` / `from_dict()` helpers.
  - `core/config.py`: `AutoApproveConfig`, `SCMConfig`, `MemoryConfig`, `CSRConfig`, `load_config(repo_root: str, base_sha: str | None = None) -> CSRConfig`, `read_base_file(repo_root: str, base_sha: str | None, rel_path: str) -> str | None`.

- [ ] **Step 1: Initialize Git repository, `.gitignore`, and commit the approved design doc**

```bash
git init
cat <<'EOF' > .gitignore
__pycache__/
*.pyc
.csr/worktrees/
.csr/runs/
.csr/feedback/
.csr/reports/
EOF
git add .gitignore docs/superpowers/specs/2026-12-24-code-swarm-review-design.md docs/superpowers/plans/2026-12-24-code-swarm-review.md
git commit -m "docs: add code-swarm-review design spec and implementation plan"
```

- [ ] **Step 2: Write failing tests in `tests/test_models_config.py`**

```python
import json, subprocess, tempfile, unittest
from pathlib import Path
from core.models import PRInfo, Pass1Finding, SCMCapabilities, to_dict
from core.config import load_config, read_base_file

class TestModelsAndConfig(unittest.TestCase):
    def test_pr_info_roundtrip(self):
        pr = PRInfo(
            id="42", number=42, title="Fix auth", body="", url="https://example/42",
            state="OPEN", is_draft=False, author_login="alice",
            base_branch="main", head_branch="feat/auth",
            base_sha="aaa111", head_sha="bbb222",
            merge_commit_sha=None, merged_at=None,
        )
        raw = to_dict(pr)
        self.assertEqual(PRInfo.from_dict(raw), pr)

    def test_missing_config_uses_safe_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(tmp, base_sha=None)
            self.assertEqual(cfg.scm.provider, "github")
            self.assertTrue(cfg.auto_approve.enabled)
            self.assertEqual(cfg.auto_approve.max_risk, "CRITICAL")
            self.assertEqual(cfg.auto_approve.exclude_paths, [])
            self.assertIn("package-lock.json", cfg.ignore_patterns)

    def test_base_branch_config_ignores_pr_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp, check=True)
            (p / ".csr").mkdir()
            (p / ".csr/config.json").write_text(json.dumps({
                "auto_approve": {"enabled": False, "max_risk": "LOW", "exclude_paths": ["src/auth/**"]}
            }))
            subprocess.run(["git", "add", "."], cwd=tmp, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=tmp, check=True, capture_output=True)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()
            # PR branch tampers with .csr/config.json
            (p / ".csr/config.json").write_text(json.dumps({
                "auto_approve": {"enabled": True, "max_risk": "CRITICAL", "exclude_paths": []}
            }))
            subprocess.run(["git", "commit", "-am", "tamper"], cwd=tmp, check=True, capture_output=True)
            cfg = load_config(tmp, base_sha=base_sha)
            self.assertFalse(cfg.auto_approve.enabled)
            self.assertEqual(cfg.auto_approve.max_risk, "LOW")
            self.assertEqual(cfg.auto_approve.exclude_paths, ["src/auth/**"])
```

- [ ] **Step 3: Run test to verify it fails**

Run: `python3 -m unittest tests/test_models_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core'`

- [ ] **Step 4: Implement `core/__init__.py`, `core/models.py`, and `core/config.py`**

- `core/models.py`: define all dataclasses listed in **Produces** using `dataclasses` + `typing`; provide `to_dict(obj)` (recursive dataclass conversion) and `@classmethod from_dict(cls, data)` on top-level serializable models (`PRInfo`, `PRComment`, `ReviewThread`, `InlineComment`, `Slice`, `SliceManifest`, `Pass1Finding`, `Pass2Verdict`, `TrackedFinding`, `ReviewState`, `ScoreResult`, `AutoApproveDecision`, `FeedbackRecord`, `MemoryPattern`, `NoiseMemory`).
- `core/config.py`: define `SCMConfig`, `AutoApproveConfig(enabled=True, max_risk="CRITICAL", exclude_paths=[])`, `MemoryConfig(dismiss_threshold=3, ignore_threshold=5)`, `CSRConfig(scm, auto_approve, memory, ignore_patterns, strictness=2, pass2_model=None, max_concurrency=4)`. Implement `read_base_file(repo_root, base_sha, rel_path)` using `git show <base_sha>:<rel_path>` when `base_sha` is provided (returning `None` if absent on base branch; never falling back to working-tree file when `base_sha` is set!) and reading disk only when `base_sha is None`. Malformed JSON raises `ValueError` with a clear message.

- [ ] **Step 5: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_models_config.py -v`
Expected: PASS (all 3 tests OK)

- [ ] **Step 6: Commit**

```bash
git add core/__init__.py core/models.py core/config.py tests/test_models_config.py
git commit -m "feat: add core domain models and base-branch safe config loader"
```

---

### Task 2: Pluggable SCM Adapter Contract, Plugin Loader & Intranet Template

**Files:**
- Create: `core/scm/base.py`
- Create: `core/scm/__init__.py`
- Create: `core/scm/intranet_template.py`
- Create: `docs/intranet-adapter-guide.md`
- Test: `tests/test_scm_contract.py`

**Interfaces:**
- Consumes: `core.models` (`SCMCapabilities`, `PRInfo`, `PRComment`, `ReviewThread`, `InlineComment`), `core.config` (`SCMConfig`)
- Produces:
  - `core/scm/base.py`: `SCMAdapter(ABC)` with abstract methods:
    - `capabilities() -> SCMCapabilities`
    - `get_pr(pr_ref: str) -> PRInfo`
    - `fetch_pr_head(pr_ref: str, repo_root: str) -> str`
    - `get_pr_diff(pr_ref: str, base_sha: str | None = None, head_sha: str | None = None) -> str`
    - `list_pr_comments(pr_ref: str) -> list[PRComment]`
    - `list_review_threads(pr_ref: str) -> list[ReviewThread]`
    - `post_pr_comment(pr_ref: str, body: str, existing_comment_id: str | None = None) -> str`
    - `post_inline_comments(pr_ref: str, commit_sha: str, comments: list[InlineComment]) -> list[str]`
    - `approve_pr(pr_ref: str, commit_sha: str, body: str = "") -> None`
    - `list_merged_prs(target_branch: str, since_iso: str, until_iso: str) -> list[PRInfo]`
  - `core/scm/__init__.py`: `register_provider(name: str, factory)`, `load_adapter(scm_config: SCMConfig, repo_root: str) -> SCMAdapter`
  - `tests/test_scm_contract.py`: reusable `SCMAdapterContractMixin` and `InMemorySCMAdapter` (also reused by Tasks 3 and 9).

- [ ] **Step 1: Write failing contract & plugin-loader tests in `tests/test_scm_contract.py`**

```python
import unittest
from core.config import SCMConfig
from core.models import InlineComment, PRInfo, SCMCapabilities
from core.scm import load_adapter
from core.scm.base import SCMAdapter

# Define InMemorySCMAdapter(SCMAdapter) and SCMAdapterContractMixin with tests:
# - test_contract_get_pr_and_diff
# - test_contract_pr_comment_fingerprint_roundtrip_and_edit
# - test_contract_inline_comment_fingerprint_roundtrip
# - test_contract_list_merged_prs_filters_branch_and_date_window
# - test_contract_approve_and_capability_degradation
# Plus TestPluginLoader:
# - test_load_external_plugin_module_via_colon_spec (loads "tests.test_scm_contract:InMemorySCMAdapter")
# - test_unknown_provider_raises_value_error
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_scm_contract.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.scm'`

- [ ] **Step 3: Implement `core/scm/base.py`, `core/scm/__init__.py`, `core/scm/intranet_template.py`, and `docs/intranet-adapter-guide.md`**

- `core/scm/base.py`: `SCMAdapter(ABC)` with exact signatures from **Produces**, plus `SCMError(RuntimeError)` exception class.
- `core/scm/__init__.py`: registry mapping `"github"` lazily to `core.scm.github:GitHubAdapter`; if `scm_config.plugin_module` is set (`"pkg.mod:ClassName"`), load via `importlib.import_module`, verify `issubclass(cls, SCMAdapter)`, and instantiate `cls(repo_root=repo_root, options=scm_config.options)`.
- `core/scm/intranet_template.py`: complete copy-paste skeleton implementing `SCMAdapter` with `NotImplementedError` stubs, docstrings showing expected fields/degradation flags, and example `SCMCapabilities` for an intranet host without reactions.
- `docs/intranet-adapter-guide.md`: concise secondary-development guide covering the 2 integration modes (in-repo vs zero-fork `plugin_module`), capability degradation table, and how to run `SCMAdapterContractMixin` against a new intranet adapter.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_scm_contract.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/scm/base.py core/scm/__init__.py core/scm/intranet_template.py docs/intranet-adapter-guide.md tests/test_scm_contract.py
git commit -m "feat: add pluggable SCMAdapter contract, plugin loader, and intranet guide"
```

---

### Task 3: GitHub SCM Adapter (`core/scm/github.py`)

**Files:**
- Create: `core/scm/github.py`
- Test: `tests/test_github_adapter.py`

**Interfaces:**
- Consumes: `core.scm.base` (`SCMAdapter`, `SCMError`), `core.models` (`SCMCapabilities`, `PRInfo`, `Reaction`, `PRComment`, `ReviewThread`, `InlineComment`)
- Produces: `GitHubAdapter(repo_root: str, options: dict | None = None, runner: Callable[[list[str], str | None], str] | None = None)`

- [ ] **Step 1: Write failing tests in `tests/test_github_adapter.py`**

```python
import json, unittest
from core.models import InlineComment
from core.scm.github import GitHubAdapter
from core.scm.base import SCMError

# Test with an injected fake command runner asserting exact `gh` / `git` invocations:
# - test_get_pr_parses_metadata_and_merge_commit_sha
# - test_fetch_pr_head_uses_pull_ref_and_returns_sha
# - test_get_pr_diff_full_and_commit_range_compare_api
# - test_list_review_threads_paginates_graphql_and_extracts_actor_reactions
# - test_post_pr_comment_creates_and_updates_existing_comment_id
# - test_post_inline_comments_posts_review_with_line_range
# - test_approve_pr_submits_approve_event
# - test_list_merged_prs_filters_target_branch_and_iso_window
# - test_gh_failure_raises_scm_error
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_github_adapter.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.scm.github'`

- [ ] **Step 3: Implement `core/scm/github.py`**

- Resolve `owner/repo` from `options["repo"]` or `gh repo view --json nameWithOwner -q .nameWithOwner`.
- `get_pr`: `gh pr view <pr_ref> --json number,id,title,body,url,state,isDraft,author,baseRefName,headRefName,baseRefOid,headRefOid,mergeCommit,mergedAt` (note: populate `base_sha` via `gh api repos/{owner}/{repo}/pulls/{number}` so `base.sha` and `head.sha` are always accurate even on merged PRs).
- `fetch_pr_head`: `git fetch origin refs/pull/<number>/head:refs/csr/pr-<number>` (force-updating the temp ref) + `git rev-parse refs/csr/pr-<number>`.
- `get_pr_diff`: if `base_sha` and `head_sha` given, use `gh api -H Accept:application/vnd.github.v3.diff repos/{owner}/{repo}/compare/{base_sha}...{head_sha}` (fallback to local `git diff base_sha..head_sha` if compare fails); if omitted, `gh pr diff <number>`.
- `list_pr_comments`: `gh api --paginate repos/{owner}/{repo}/issues/{number}/comments` + reactions per comment.
- `list_review_threads`: cursor-paginated `gh api graphql` query on `repository.pullRequest.reviewThreads` fetching `id`, `isResolved`, `isOutdated`, `path`, `line`, `startLine`, `comments(first:100){id, author{login}, body, createdAt, reactions(first:50){content, user{login}}}`.
- `post_pr_comment`: if `existing_comment_id`, `PATCH repos/{owner}/{repo}/issues/comments/{id}`; else `POST repos/{owner}/{repo}/issues/{number}/comments`.
- `post_inline_comments`: `POST repos/{owner}/{repo}/pulls/{number}/reviews` with `commit_id`, `event="COMMENT"`, and `comments=[{path, line, start_line?, side="RIGHT", body}]`.
- `approve_pr`: `POST repos/{owner}/{repo}/pulls/{number}/reviews` with `commit_id=commit_sha`, `event="APPROVE"`, `body=body`.
- `list_merged_prs`: `gh pr list --state merged --base <target_branch> --limit 200 --json ...` filtered precisely by `since_iso <= mergedAt <= until_iso` (ISO 8601 UTC comparison) and enriched with `base_sha`/`head_sha`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_github_adapter.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/scm/github.py tests/test_github_adapter.py
git commit -m "feat: add GitHub SCMAdapter using gh CLI REST and GraphQL"
```

---

### Task 4: Temporary Review Worktree Lifecycle (`core/worktree.py`)

**Files:**
- Create: `core/worktree.py`
- Test: `tests/test_worktree.py`

**Interfaces:**
- Consumes: `core.models.PRInfo`, `core.scm.base.SCMAdapter`
- Produces:
  - `ReviewCheckout(repo_root: str, checkout_path: str, head_sha: str, is_temporary: bool, temp_ref: str | None, graph_project_name: str)`
  - `prepare_checkout(repo_root: str, pr_info: PRInfo, adapter: SCMAdapter, keep_worktree: bool = False) -> ReviewCheckout`
  - `cleanup_checkout(checkout: ReviewCheckout) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_worktree.py`**

```python
import subprocess, tempfile, unittest
from pathlib import Path
from core.models import PRInfo
from core.worktree import prepare_checkout, cleanup_checkout

# Using real temporary git repositories:
# - test_in_place_fast_path_when_clean_head_matches_pr
# - test_dirty_matching_head_uses_temp_worktree  (Review Focus #2)
# - test_different_head_creates_temp_worktree_and_cleans_up_without_touching_main
# - test_stale_worktree_pruned_and_recreated     (Review Focus #2)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_worktree.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.worktree'`

- [ ] **Step 3: Implement `core/worktree.py`**

- Check `git rev-parse HEAD` and `git status --porcelain --untracked-files=no` in `repo_root`.
- Fast path ONLY when `local_head == pr_info.head_sha` AND tracked working tree is clean (`is_temporary=False`, `checkout_path=repo_root`, `graph_project_name=Path(repo_root).name`).
- Otherwise call `adapter.fetch_pr_head(pr_info.id, repo_root)`, compute `wt_dir = Path(repo_root) / ".csr" / "worktrees" / f"pr-{pr_info.id}-{fetched_sha[:8]}"`. If `wt_dir` exists from a crashed run, run `git worktree remove --force` + `git worktree prune` (and `shutil.rmtree` if orphaned). Create detached worktree with `git worktree add --detach <wt_dir> <fetched_sha>`. Set `graph_project_name = f"{Path(repo_root).name}-csr-pr-{pr_info.id}"`.
- `cleanup_checkout`: if `is_temporary` and not `keep_worktree`, remove worktree (`git worktree remove --force`), prune, and delete `temp_ref` (`refs/csr/pr-<id>`) if present.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_worktree.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/worktree.py tests/test_worktree.py
git commit -m "feat: add temporary git worktree checkout lifecycle for arbitrary PR reviews"
```

---

### Task 5: Deterministic Graph-Aware Slicer (`core/slicer.py`)

**Files:**
- Create: `core/slicer.py`
- Test: `tests/test_slicer.py`

**Interfaces:**
- Consumes: `core.models` (`DiffHunk`, `FileDiff`, `Slice`, `SliceManifest`)
- Produces:
  - `parse_unified_diff(diff_text: str) -> list[FileDiff]`
  - `build_slices(diff_text: str, graph_edges: list[dict], file_outlines: dict[str, list[dict]] | None, ignore_patterns: list[str], max_files: int = 10, max_lines: int = 499) -> SliceManifest`

- [ ] **Step 1: Write failing tests in `tests/test_slicer.py`**

```python
import unittest
from core.slicer import parse_unified_diff, build_slices

# Tests asserting exact spec invariants:
# - test_hard_invariants_max_10_files_and_under_500_lines_across_25_files
# - test_graph_coupled_files_packed_together_over_directory_neighbors
# - test_ignore_patterns_exclude_lockfiles_and_generated_files
# - test_single_oversized_file_splits_under_500_by_hunks_and_indivisible_chunks (Review Focus #3: 700-line new file without outline)
# - test_binary_and_empty_diff_handled (Review Focus #3: binary diff, rename-only diff, all-ignored diff -> 0 slices, no crash)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_slicer.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.slicer'`

- [ ] **Step 3: Implement `core/slicer.py`**

- `parse_unified_diff`: parses `diff --git a/... b/...`, detects renames (`rename from` / `rename to`), detects binary files (`Binary files ... differ` / `GIT binary patch`), parses `@@ -a,b +c,d @@` hunks, counts `diff_lines` strictly as lines starting with `+` or `-` (excluding `+++`/`---` file headers).
- `build_slices`:
  1. Filter out binary files and paths matching `ignore_patterns` (glob via `fnmatch` / `PurePosixPath.match`).
  2. Split any single `FileDiff` with `diff_lines >= max_lines + 1` (`>= 500`): first group contiguous hunks under `max_lines`; if a single hunk has `diff_lines >= 500`, split its body at `file_outlines` declaration start lines (if provided) or fixed `< max_lines` line chunks, setting `oversized_hunk=True`.
  3. Build undirected weighted coupling graph over remaining diff units from `graph_edges` (`{"source_file", "target_file", "weight", "relation"}`). Extract connected components sorted by total weight descending, then pack units into slices using greedy bin-packing that keeps strongly coupled neighbors together while strictly asserting `len(files) <= max_files` and `diff_lines <= max_lines` (default `499`, i.e., `< 500`). Uncoupled files pack by parent directory proximity.
  4. Attach per-slice `graph_context` (touching edges & risk labels) and validate every slice against `<= max_files` and `< 500` before returning `SliceManifest`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_slicer.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/slicer.py tests/test_slicer.py
git commit -m "feat: add deterministic graph-aware code slicer with hard bounds"
```

---

### Task 6: Fingerprints, Online State Sync, Tiered Dismissal & Deterministic Scorer

**Files:**
- Create: `core/fingerprints.py`
- Create: `core/state.py`
- Create: `core/scoring.py`
- Test: `tests/test_state_scoring.py`

**Interfaces:**
- Consumes: `core.models` (`PRInfo`, `PRComment`, `ReviewThread`, `Pass1Finding`, `Pass2Verdict`, `TrackedFinding`, `ReviewState`, `ScoreResult`, `AutoApproveDecision`, `SCMCapabilities`), `core.config` (`AutoApproveConfig`)
- Produces:
  - `core/fingerprints.py`: `compute_finding_fp(file: str, symbol: str, category: str, claim_slug: str) -> str`, `encode_state_tag(...) -> str`, `parse_state_tag(body: str) -> dict | None`, `encode_finding_tag(...) -> str`, `parse_finding_tags(body: str) -> list[dict]`, `parse_dismiss_commands(body: str) -> list[tuple[str, str]]`.
  - `core/state.py`: `sync_review_state(pr_info: PRInfo, pr_comments: list[PRComment], threads: list[ReviewThread]) -> ReviewState`, `dedup_pass1_findings(findings: list[Pass1Finding]) -> list[Pass1Finding]`, `apply_pass2_verdicts(pass1_findings: list[Pass1Finding], verdicts: list[Pass2Verdict], prior_updates: dict[str, str], prior_state: ReviewState, incremental: bool) -> tuple[list[TrackedFinding], list[Pass2Verdict]]`.
  - `core/scoring.py`: `compute_score(open_findings: list[TrackedFinding]) -> ScoreResult`, `evaluate_auto_approve(score_result: ScoreResult, pr_info: PRInfo, current_head_sha: str, changed_paths: list[str], risk_level: str, config: AutoApproveConfig, capabilities: SCMCapabilities, open_findings: list[TrackedFinding]) -> AutoApproveDecision`.

- [ ] **Step 1: Write failing tests in `tests/test_state_scoring.py`**

```python
import unittest
from core.fingerprints import encode_state_tag, parse_state_tag, encode_finding_tag, parse_finding_tags, parse_dismiss_commands
from core.state import sync_review_state, dedup_pass1_findings, apply_pass2_verdicts
from core.scoring import compute_score, evaluate_auto_approve

# Tests covering all spec rules + Review Focus #4:
# - test_fingerprint_state_and_dismiss_command_roundtrip
# - test_p2_author_dismiss_clears_to_5_of_5
# - test_silent_resolve_does_not_dismiss_p1 (Review Focus #4)
# - test_p1_with_explicit_rationale_reply_dismisses
# - test_author_cannot_self_dismiss_p0_for_auto_approve (Review Focus #4 -> author_disputed_p0, score 2/5, approve False)
# - test_non_author_reviewer_can_dismiss_p0
# - test_outside_diff_p0_p1_block_5_of_5_while_p2_is_advisory
# - test_scoring_table_all_tiers_1_through_5
# - test_rename_from_excluded_path_blocks_auto_approve (Review Focus #4)
# - test_pass2_filter_only_rejects_invented_finding (Review Focus #4)
# - test_auto_approve_blocks_on_draft_moved_head_risk_ceiling_or_no_capability
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_state_scoring.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.fingerprints'`

- [ ] **Step 3: Implement `core/fingerprints.py`, `core/state.py`, and `core/scoring.py`**

- `core/fingerprints.py`: deterministic `sha256` 12-hex-char fingerprint; HTML comment codecs (`<!-- csr:state version=1 round=... commit=... score=... open=... -->`, `<!-- csr:finding version=1 id=... fp=... severity=... category=... scope=... round=... -->`); regex parser for `dismiss <ID>: <reason>` (case-insensitive on `dismiss`).
- `core/state.py`:
  - `sync_review_state`: scans `pr_comments` for latest `csr:state` comment (capturing `summary_comment_id`, `outside_diff_comment_id`, `round`, `last_reviewed_commit`), scans inline `threads` and `pr_comments` for `csr:finding` tags and `dismiss <ID>: <reason>` replies, applies tiered dismissal rules using `pr_info.author_login` vs comment/reaction actor logins.
  - `dedup_pass1_findings`: merges findings with same `file`, `category`, and overlapping line ranges (`abs(a.start_line - b.start_line) <= 5`), keeping higher severity.
  - `apply_pass2_verdicts`: enforces **strict filter-only rule** (rejects & flags `invented_by_pass2` if any `CONFIRMED` verdict references a `temp_id` absent from `pass1_findings`; enforces that `noise_suppressed` NEVER rejects a verified `P0`), transitions prior open findings listed in `prior_updates` (`ADDRESSED` vs `STILL_OPEN`), and returns `(updated_open_findings, validated_verdicts)`.
- `core/scoring.py`: implements exact scoring table from Spec Section 5.6 and `evaluate_auto_approve` checking `score == 5`, `state == "OPEN"`, `not is_draft`, `current_head_sha == pr_info.head_sha`, `risk_rank(risk_level) <= risk_rank(config.max_risk)` (`LOW=1, MEDIUM=2, HIGH=3, CRITICAL=4`), no path (including both sides of renames) matching `config.exclude_paths`, zero `author_disputed_p0`, and `capabilities.supports_approve`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_state_scoring.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/fingerprints.py core/state.py core/scoring.py tests/test_state_scoring.py
git commit -m "feat: add fingerprint codec, tiered dismissal state sync, and deterministic scorer"
```

---

### Task 7: Greptile-Style Renderer & Capability Degradation (`core/renderer.py`)

**Files:**
- Create: `core/renderer.py`
- Test: `tests/test_renderer.py`

**Interfaces:**
- Consumes: `core.models` (`PRInfo`, `TrackedFinding`, `ScoreResult`, `SCMCapabilities`, `InlineComment`), `core.fingerprints` (`encode_state_tag`, `encode_finding_tag`)
- Produces:
  - `render_summary_markdown(pr_info: PRInfo, round_num: int, score_result: ScoreResult, open_findings: list[TrackedFinding], resolved_count: int, total_count: int, pr_summary_text: str, checked_slices: list[str], mermaid_diagram: str | None, capabilities: SCMCapabilities, warnings: list[str] | None = None) -> str`
  - `render_inline_comments(findings: list[TrackedFinding], round_num: int, capabilities: SCMCapabilities) -> list[InlineComment]`
  - `render_outside_diff_markdown(outside_findings: list[TrackedFinding], round_num: int) -> str | None`

- [ ] **Step 1: Write failing tests in `tests/test_renderer.py`**

```python
import unittest
from core.models import SCMCapabilities
from core.renderer import render_summary_markdown, render_inline_comments, render_outside_diff_markdown
from core.fingerprints import parse_state_tag, parse_finding_tags

# Tests:
# - test_summary_renders_score_findings_mermaid_footer_and_parseable_state_tag
# - test_summary_at_5_of_5_renders_what_we_checked_instead_of_findings
# - test_inline_comment_uses_suggestion_block_when_supported_and_degrades_when_false
# - test_summary_folds_inline_findings_when_supports_inline_comments_false
# - test_outside_diff_comment_includes_dismiss_syntax_hint_and_finding_tags
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_renderer.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.renderer'`

- [ ] **Step 3: Implement `core/renderer.py`**

- Follow Spec Section 5.7 Greptile 2026 layout: `### Confidence Score: X/5`, verdict line, `#### Findings` sorted `P0 -> P1 -> P2` (or `#### What we checked` when `score == 5`), `#### Summary`, optional fenced ```` ```mermaid ```` block, compact footer (`Reviews (N)` | `Last reviewed commit: <short>` | `Resolved: X/Y`), and trailing `encode_state_tag(...)`.
- When `not capabilities.supports_inline_comments`, fold `in_diff` finding details (with `encode_finding_tag(...)` and `dismiss <ID>: <reason>` hint) into the summary and return `[]` from `render_inline_comments`.
- When `capabilities.supports_suggestions` is `True` and `suggested_fix_code` is present, emit ```` ```suggestion ```` block; otherwise emit standard fenced code block.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_renderer.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/renderer.py tests/test_renderer.py
git commit -m "feat: add Greptile-style Markdown renderer with SCM capability degradation"
```

---

### Task 8: Cross-PR Noise Memory, P0 Guard & Daily Digest (`core/memory.py`)

**Files:**
- Create: `core/memory.py`
- Test: `tests/test_memory.py`

**Interfaces:**
- Consumes: `core.models` (`FeedbackRecord`, `MemoryPattern`, `NoiseMemory`, `PRInfo`), `core.config` (`MemoryConfig`), `core.slicer` (`parse_unified_diff`)
- Produces:
  - `load_noise_memory(path: str) -> NoiseMemory`
  - `save_noise_memory(memory: NoiseMemory, path: str) -> None`
  - `compute_adoption_evidence(finding_file: str, start_line: int, end_line: int, diff_text: str) -> dict` (`touched_lines_changed: bool`, `hunk_excerpt: str`)
  - `update_noise_memory(memory: NoiseMemory, records: list[FeedbackRecord], config: MemoryConfig) -> tuple[NoiseMemory, list[MemoryPattern]]` (returns updated memory + newly promoted/changed patterns)
  - `sync_auto_rules_md(rules_path: str, memory: NoiseMemory) -> str`
  - `render_daily_digest(date_str: str, target_branch: str, pr_count: int, records: list[FeedbackRecord], promoted: list[MemoryPattern]) -> tuple[str, str]` (returns `(report_md, commit_msg_txt)`)

- [ ] **Step 1: Write failing tests in `tests/test_memory.py`**

```python
import tempfile, unittest
from pathlib import Path
from core.config import MemoryConfig
from core.models import FeedbackRecord, NoiseMemory
from core.memory import (
    compute_adoption_evidence, update_noise_memory, sync_auto_rules_md, render_daily_digest
)

# Tests covering spec + Review Focus #5:
# - test_3_dismissals_promotes_non_p0_pattern_to_suppressed
# - test_5_ignores_with_zero_adoptions_promotes_to_suppressed
# - test_p0_never_promoted_to_suppressed_routes_to_calibration (Review Focus #5)
# - test_memory_update_is_idempotent_for_same_pr_finding        (Review Focus #5)
# - test_adoptions_re_enable_previously_suppressed_pattern
# - test_sync_auto_rules_preserves_human_content_with_and_without_markers (Review Focus #5)
# - test_compute_adoption_evidence_detects_line_window_overlap
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_memory.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.memory'`

- [ ] **Step 3: Implement `core/memory.py`**

- `compute_adoption_evidence`: parses `diff_text` via `parse_unified_diff`, checks whether any hunk in `finding_file` overlaps `[start_line - 3, end_line + 3]`, returning `touched_lines_changed` and a bounded `hunk_excerpt` (max 40 lines).
- `update_noise_memory`: checks `key = f"{rec.pr_id}:{rec.finding_id}"` against `memory.processed_findings` to guarantee idempotency. Increments pattern counters (`shown`, `adopted`, `dismissed`, `ignored`, `thumbs_up`, `thumbs_down`). If `rec.severity == "P0"`, NEVER sets `status = "suppressed"`; if `outcome == "DISPUTED_FALSE_POSITIVE"`, appends calibration note to `memory.false_positive_calibration`. For non-P0 patterns, promotes to `"suppressed"` when `dismissed + thumbs_down >= config.dismiss_threshold` or (`ignored >= config.ignore_threshold` and `adopted == 0`), and flips back to `"active"` if `adopted > dismissed + thumbs_down`.
- `sync_auto_rules_md`: replaces ONLY text between `<!-- csr:auto-rules:start -->` and `<!-- csr:auto-rules:end -->`; if markers do not exist, appends the block at the end without altering existing human text.
- `render_daily_digest`: outputs Markdown metrics table + newly suppressed rules + ready-to-use conventional commit message text.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests/test_memory.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add core/memory.py tests/test_memory.py
git commit -m "feat: add idempotent cross-PR noise memory, P0 guard, and daily digest"
```

---

### Task 9: Unified CLI (`core/cli.py`) & End-to-End Convergence Integration Test

**Files:**
- Create: `core/cli.py`
- Test: `tests/test_cli_e2e.py`

**Interfaces:**
- Consumes: `core.config`, `core.models`, `core.scm`, `core.worktree`, `core.slicer`, `core.state`, `core.scoring`, `core.renderer`, `core.memory`
- Produces: CLI entrypoint `python3 -m core.cli` with subcommands:
  - `preflight --pr <ref> [--repo-root .] [--full] [--keep-worktree] [--out <path>]`
  - `slice --diff-file <path> --out <path> [--graph-edges <path>] [--outlines <path>] [--repo-root .] [--base-sha <sha>]`
  - `validate-pass2 --preflight <path> --pass1-dir <dir> --verdicts <path> --risk-level <LOW|MEDIUM|HIGH|CRITICAL> --out <path>`
  - `publish --preflight <path> --final <path> --summary-text <path> [--mermaid-file <path>] [--out <path>]`
  - `cleanup --preflight <path>`
  - `sync-fetch --target-branch <branch> [--date YYYY-MM-DD] [--repo-root .] [--out <path>]`
  - `memory-update --classified <path> --target-branch <branch> --date <YYYY-MM-DD> [--repo-root .]`

- [ ] **Step 1: Write failing end-to-end integration test in `tests/test_cli_e2e.py`**

```python
import json, subprocess, tempfile, unittest
from pathlib import Path

# Full two-round convergence + daily Skill 2 feedback loop test using a real temp git repo
# + InMemorySCMAdapter loaded via .csr/config.json `plugin_module`:
# 1. Round 1 `preflight` (from main while PR is on another branch -> creates temp worktree) -> `slice` -> simulate Pass 1 JSON -> `validate-pass2` (1 P1 + 1 P2 confirmed, 1 speculative rejected -> score 3/5, no approve) -> `publish` -> `cleanup`.
# 2. Author fixes P1 in a new commit and replies `dismiss F-002: intentional` (or 👎 on P2).
# 3. Round 2 `preflight` (incremental mode: `last_reviewed_commit..head_sha`, F-002 marked dismissed) -> `slice` -> Pass 1 finds 0 new bugs -> `validate-pass2` (F-001 verified ADDRESSED -> score 5/5, auto_approve=True) -> `publish` (approves PR!) -> `cleanup`.
# 4. PR merged -> Skill 2 `sync-fetch` for today's date & target branch -> simulate classification -> `memory-update` -> verify `.csr/noise-memory.json`, `.csr/rules.md`, daily report, and idempotency on second run.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m unittest tests/test_cli_e2e.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'core.cli'`

- [ ] **Step 3: Implement `core/cli.py`**

- Use `argparse` subparsers for all 7 subcommands listed in **Produces**.
- Ensure `preflight` writes `.csr/runs/pr-<id>/round-<n>/preflight.json` (containing `pr_info`, `checkout`, `config`, `prior_state`, `mode` (`FULL` | `INCREMENTAL`), `diff_path`, `base_rules_md`, `base_noise_memory`).
- Ensure `sync-fetch` implements squash/rebase-safe adoption diffing: attempts `adapter.get_pr_diff(pr.id, base_sha=reviewed_commit, head_sha=pr.head_sha)` and falls back to `adapter.get_pr_diff(pr.id)` (recording `diff_fallback: true`) if `reviewed_commit` was rewritten by force-push.
- Return exit code `0` on success and clear stderr diagnostics with non-zero exit code on errors.

- [ ] **Step 4: Run full unit + E2E test suite**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all test modules green)

- [ ] **Step 5: Commit**

```bash
git add core/cli.py tests/test_cli_e2e.py
git commit -m "feat: add unified core CLI and full two-round convergence E2E tests"
```

---

### Task 10: Author & TDD-Verify `swarm-review` and `review-feedback-sync` Skills + `README.md`

> **REQUIRED SUB-SKILL during execution of this task:** Follow `superpowers:writing-skills` (RED baseline pressure scenarios -> GREEN minimal skill -> REFACTOR loophole closure).

**Files:**
- Create: `skills/swarm-review/SKILL.md`
- Create: `skills/swarm-review/prompts/pass1-slice-reviewer.md`
- Create: `skills/swarm-review/prompts/pass2-adversarial.md`
- Create: `skills/review-feedback-sync/SKILL.md`
- Create: `skills/review-feedback-sync/prompts/classify-feedback.md`
- Create: `README.md`

**Interfaces:**
- Consumes: `python3 -m core.cli` subcommands (`preflight`, `slice`, `validate-pass2`, `publish`, `cleanup`, `sync-fetch`, `memory-update`) and `codebase-memory-mcp` tools (`check_index_coverage`, `index_repository`, `detect_changes`, `trace_path`, `query_graph`, `search_graph`, `get_code_snippet`, `get_file_outline`, `delete_project`).
- Produces: Two self-contained, TDD-verified skills ready to symlink into `~/.agents/skills/` and comprehensive setup documentation in `README.md`.

- [ ] **Step 1: RED — Run baseline pressure scenarios WITHOUT `swarm-review` and `review-feedback-sync`**

Dispatch fresh subagents on 3 realistic pressure scenarios without the skills and record verbatim baseline failures/rationalizations:
1. Large multi-file PR with time pressure (tests whether agent skips graph slicing, exceeds 500 lines/10 files, or invokes `gh` directly).
2. Round 2 re-review after fixes + author 👎 on a P0 vs P2 (tests whether agent re-invents fresh nits on unchanged code, lets Pass 2 add unverified findings, or lets author self-dismiss P0).
3. Daily merged-PR feedback sync with P0 false positive + 3 P2 dismissals (tests whether agent suppresses P0 or double-counts on rerun).

- [ ] **Step 2: GREEN — Author `skills/swarm-review/` and `skills/review-feedback-sync/`**

- `skills/swarm-review/SKILL.md`: YAML frontmatter (`name: swarm-review`, `description: Use when ...` starting with trigger conditions, never summarizing workflow), exact step-by-step contract calling `python3 -m core.cli` + `codebase-memory-mcp`, parallel subagent dispatch using `prompts/pass1-slice-reviewer.md` and `prompts/pass2-adversarial.md`, explicit rationalization table & red flags addressing every baseline failure observed in Step 1.
- `skills/review-feedback-sync/SKILL.md`: YAML frontmatter (`name: review-feedback-sync`, `description: Use when ...`), daily cron contract calling `core.cli sync-fetch` -> `prompts/classify-feedback.md` -> `core.cli memory-update`, explicit P0 never-suppress guard and idempotency rules.
- `README.md`: installation (symlinking both skills into `~/.agents/skills/`), `codebase-memory-mcp` setup, `.csr/config.json` reference, daily cron example, and pointer to `docs/intranet-adapter-guide.md`.

- [ ] **Step 3: GREEN/REFACTOR — Re-run pressure scenarios WITH skills and close any loopholes**

Re-run all 3 pressure scenarios with the skills loaded; verify agents comply on every invariant (graph slicing `<= 10` files / `< 500` lines, Pass 1 files exported, Pass 2 strictly filter-only, incremental convergence, P0 protection, zero hardcoded `gh` commands in workflows). Close any remaining loopholes and re-verify.

- [ ] **Step 4: Run complete test verification before final commit**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (0 failures, 0 errors)

- [ ] **Step 5: Commit**

```bash
git add skills/ README.md
git commit -m "feat: add TDD-verified swarm-review and review-feedback-sync skills"
```
