# code-swarm-review

Two-skill, graph-backed, strictly converging AI code review system built on a zero-dependency Python 3.10+ deterministic core (`core/`), local code-graph intelligence via `codebase-memory-mcp`, and a pluggable `SCMAdapter` interface for GitHub and internal intranet Git platforms.

## Overview

- **`swarm-review` (Skill 1)**: Reviews PRs/MRs in isolated temporary `git worktree` checkouts (when `HEAD != pr.head_sha`), slices diffs deterministically with `codebase-memory-mcp` coupling (`<= 10` files and `< 500` diff lines per slice), runs parallel Pass 1 recall subagents into JSON files, runs Pass 2 strict filter-only adversarial falsification, computes a deterministic `1–5` confidence score, publishes Greptile-style comments with hidden HTML convergence fingerprints, and conditionally calls `approve_pr` at `5/5`.
- **`review-feedback-sync` (Skill 2)**: Daily feedback-mining skill that harvests merged PR findings, replies, reactions, and squash/rebase-safe adoption evidence on a target branch, updates `.csr/noise-memory.json` and the auto-managed block in `.csr/rules.md` idempotently (never suppressing `P0`), and writes a daily digest plus a ready-to-use `.commit-msg.txt`.
- **Pluggable SCM Layer (`core/scm/`)**: Built-in `GitHubAdapter` (`gh` CLI) plus a clean `SCMAdapter` ABC, capability degradation matrix, and reusable contract test suite for intranet Git platforms.

## Architecture

```text
+-----------------------------------+    +--------------------------------------+
|  Skill 1: swarm-review            |    |  Skill 2: review-feedback-sync       |
|  - Pass 1 parallel slice recall   |    |  - classify-feedback.md              |
|  - Pass 2 filter-only verifier    |    |    (ADOPTED/DISMISSED/DISPUTED/      |
+-----------------+-----------------+    |     IGNORED)                         |
                  |                      +------------------+-------------------+
                  v                                         v
+------------------------------------------------------------------------------------+
|                        python3 -m core.cli  (Python 3.10+ stdlib)                  |
| preflight | slice | validate-pass2 | publish | cleanup | sync-fetch | memory-update|
+--------+-----------------------------------+---------------------------------------+
         |                                   |
         v                                   v
+------------------------+       +----------------------------------------------+
| codebase-memory-mcp    |       | SCMAdapter (core/scm/base.py)                |
| - index_repository     |       | - Built-in: GitHubAdapter (`gh` CLI)         |
| - detect_changes       |       | - Plugin: `module:ClassName` via config      |
| - trace_path / query   |       | - Capabilities & graceful degradation        |
+------------------------+       +----------------------------------------------+
```

## Prerequisites

- **Python 3.10+** (standard library only; no `pip install` dependencies)
- **`git`** with `git worktree` support
- **`gh` CLI** (authenticated) for the built-in GitHub SCM adapter (intranet teams can replace this with a custom `SCMAdapter` plugin)
- **`codebase-memory-mcp`** configured in your agent host for local graph indexing and multi-hop tracing

## Installation

### Project-Local (Default — Already Configured in This Repo)

Both skills are exposed inside this repository under `.agents/skills/` (relative symlinks to `skills/`), so Antigravity / Gemini CLI / Codex discover them automatically when working inside `code-swarm-review`:

```text
.agents/skills/swarm-review -> ../../skills/swarm-review
.agents/skills/review-feedback-sync -> ../../skills/review-feedback-sync
```

### Global Install (Optional — Use Across Other Repositories)

To make both skills available globally in every repository on your machine, symlink them into `~/.agents/skills/`:

```bash
git clone <repo-url> ~/code/code-swarm-review
mkdir -p ~/.agents/skills
ln -s ~/code/code-swarm-review/skills/swarm-review ~/.agents/skills/swarm-review
ln -s ~/code/code-swarm-review/skills/review-feedback-sync ~/.agents/skills/review-feedback-sync
```

When invoking `python3 -m core.cli` from another repository, pass `PYTHONPATH=~/code/code-swarm-review` (or run from the `code-swarm-review` directory with `--repo-root /path/to/repo`).

## Target Repository Configuration (`.csr/`)

Committed files inside the reviewed repository (always read from the PR **base branch** during `swarm-review` so a PR cannot weaken its own review or auto-approve policy):

- `.csr/config.json` — SCM provider, auto-approve policy, memory thresholds, ignore patterns, concurrency, and optional Pass 2 model override
- `.csr/rules.md` — human-authored review rules plus the auto-managed block delimited by `<!-- csr:auto-rules:start -->` and `<!-- csr:auto-rules:end -->`
- `.csr/noise-memory.json` — idempotent cross-PR pattern counters, `processed_findings`, and `false_positive_calibration`

Gitignored ephemeral run directories (add to `.gitignore`):

```gitignore
.csr/worktrees/
.csr/runs/
.csr/feedback/
.csr/reports/
```

### `.csr/config.json` Reference

```json
{
  "scm": {
    "provider": "github",
    "plugin_module": null,
    "options": {}
  },
  "auto_approve": {
    "enabled": true,
    "max_risk": "CRITICAL",
    "exclude_paths": []
  },
  "memory": {
    "dismiss_threshold": 3,
    "ignore_threshold": 5
  },
  "ignore_patterns": [
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.lock",
    "*.generated.*",
    "*.pb.go",
    "vendor/**",
    "node_modules/**",
    "dist/**",
    "build/**"
  ],
  "strictness": 2,
  "pass2_model": null,
  "max_concurrency": 4
}
```

| Field | Default | Purpose |
| --- | --- | --- |
| `scm.provider` | `"github"` | Registered SCM provider name |
| `scm.plugin_module` | `null` | Optional `package.module:ClassName` external `SCMAdapter` plugin |
| `scm.options` | `{}` | Adapter-specific options passed to `cls(repo_root=..., options=...)` |
| `auto_approve.enabled` | `true` | Set `false` for comment-only mode |
| `auto_approve.max_risk` | `"CRITICAL"` | Maximum allowed risk level (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`) |
| `auto_approve.exclude_paths` | `[]` | Glob list that always withholds auto-approval even at `5/5` |
| `memory.dismiss_threshold` | `3` | Non-`P0` suppression threshold for `dismissed + thumbs_down` |
| `memory.ignore_threshold` | `5` | Non-`P0` suppression threshold for `ignored` when `adopted == 0` |
| `ignore_patterns` | *(see above)* | POSIX globs excluded from slicing |
| `strictness` | `2` | Review strictness (`1` = verbose / `in_diff` P2 blocks & posts inline; `2` = balanced default / P2 advisory folded in summary; `3` = critical-only / P2 suppressed) |
| `pass2_model` | `null` | Optional model hint for Pass 2 adversarial verification |
| `max_concurrency` | `4` | Maximum parallel Pass 1 slice subagents |

## Running Skill 1: `swarm-review`

Ask your agent to run `swarm-review` on a PR reference (e.g., PR `128` in `/path/to/repo`). Under the hood, the skill executes:

1. `python3 -m core.cli preflight --pr <pr-ref> --repo-root <repo-root>` (`--full` forces full diff; `--keep-worktree` keeps temp checkout)
2. `codebase-memory-mcp` indexing + `detect_changes` / `trace_path` / `query_graph` / `get_file_outline`
3. `python3 -m core.cli slice --diff-file ... --out ... --graph-edges ... --outlines ... --repo-root ... --base-sha ...`
4. Parallel Pass 1 subagents writing `<run_dir>/pass1/<slice_id>.json`
5. Pass 2 filter-only adversarial falsification writing `<run_dir>/pass2/verdicts.json`
6. `python3 -m core.cli validate-pass2 --preflight ... --pass1-dir ... --verdicts ... --risk-level ... --out ...`
7. `python3 -m core.cli publish --preflight ... --final ... --summary-text ... [--mermaid-file ...] --out ...`
8. `python3 -m core.cli cleanup --preflight ...` + `codebase-memory-mcp` `delete_project` on temporary graph indexes

See [`skills/swarm-review/SKILL.md`](skills/swarm-review/SKILL.md) for full contracts, scoring rules, and tiered dismissal authority (`P0` cannot be self-dismissed by the PR author).

## Scheduling Skill 2: `review-feedback-sync` Daily via Cron

Skill 2 writes updated `.csr/noise-memory.json`, `.csr/rules.md`, `.csr/reports/<date>-<safe_branch>.md`, and `.csr/reports/<date>-<safe_branch>.commit-msg.txt` locally without pushing. Wrap it in a cron script that invokes your agent CLI and handles git commit/push/PR creation:

```bash
#!/usr/bin/env bash
set -euo pipefail

CSR_HOME="$HOME/code/code-swarm-review"
REPO_ROOT="/path/to/your-repo"
BRANCH="main"
DATE="$(date -u +%F)"
SAFE_BRANCH="${BRANCH//\//__}"

# 1. Harvest merged PR feedback (squash/rebase-safe)
PYTHONPATH="$CSR_HOME" python3 -m core.cli sync-fetch \
  --target-branch "$BRANCH" \
  --date "$DATE" \
  --tz-offset "Z" \
  --repo-root "$REPO_ROOT"

# 2. Run your agent with skills/review-feedback-sync/prompts/classify-feedback.md
#    to produce .csr/feedback/${DATE}-${SAFE_BRANCH}.classified.json

# 3. Idempotently update noise memory, rules.md, and daily digest
PYTHONPATH="$CSR_HOME" python3 -m core.cli memory-update \
  --classified "$REPO_ROOT/.csr/feedback/${DATE}-${SAFE_BRANCH}.classified.json" \
  --target-branch "$BRANCH" \
  --date "$DATE" \
  --repo-root "$REPO_ROOT"

# 4. External wrapper commits/pushes using generated commit message if changed
if [[ -n "$(git -C "$REPO_ROOT" status --porcelain -- .csr/noise-memory.json .csr/rules.md)" ]]; then
  git -C "$REPO_ROOT" add .csr/noise-memory.json .csr/rules.md
  git -C "$REPO_ROOT" commit -F "$REPO_ROOT/.csr/reports/${DATE}-${SAFE_BRANCH}.commit-msg.txt"
  # Push or open a PR according to your repo policy
fi
```

Example crontab entry (runs daily at 02:00 UTC):

```cron
0 2 * * * /usr/local/bin/csr-daily-sync.sh >> /var/log/csr-daily-sync.log 2>&1
```

See [`skills/review-feedback-sync/SKILL.md`](skills/review-feedback-sync/SKILL.md) for the full skill contract and P0 protection guarantees.

## Running Tests

```bash
# Fast local inner loop (syntax, architecture/contract guards, wiki check, unittest)
python3 scripts/check.py

# Full verification with strict warnings, property invariants, and verify-pass-tree stamp
python3 scripts/verify.py
```

For targeted runs without wrapper scripts: `python3 -W error -m unittest discover -s tests -v`.

## Documentation & Intranet Integration

- Evergreen project wiki: [`docs/wiki/index.md`](docs/wiki/index.md)
- Engineering rules & architecture map: [`AGENTS.md`](AGENTS.md)
- Intranet SCM adapter guide: [`docs/intranet-adapter-guide.md`](docs/intranet-adapter-guide.md)
