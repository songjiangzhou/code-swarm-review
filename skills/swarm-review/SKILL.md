---
name: swarm-review
description: Use when reviewing a pull request or merge request, re-reviewing after author fixes or comment dismissals, or checking merge readiness across multi-file diffs, including repositories using internal Git platforms.
---

# Swarm Review

Graph-backed, two-pass, strictly converging PR review orchestrated through `python3 -m core.cli` and `codebase-memory-mcp`.

**Violating the letter of the rules is violating the spirit of the rules.**

## Core Architecture

- **SCM Decoupling**: Every Git-hosting operation goes through `python3 -m core.cli` (`SCMAdapter`). Never hardcode `gh` commands or ad-hoc `git fetch` / `git worktree` commands.
- **Hard Slice Bounds**: `python3 -m core.cli slice` enforces `<= 10` files and `< 500` diff lines (`max_lines=499`) per slice deterministically. Never slice manually by domain or arbitrary estimate.
- **Two-Pass Separation**: Pass 1 maximizes recall and writes JSON files; Pass 2 is **strictly filter-only** adversarial falsification and never invents new findings.
- **Base-Branch Policy**: Configuration, rules, and noise memory are loaded from the PR's base branch via `preflight.json`, never from the PR head branch.
- **Cleanup Guarantee**: Temporary detached worktrees and temporary `codebase-memory-mcp` project indexes are always cleaned up on exit (success or failure).

## Pipeline

Set `CSR_HOME` to the `code-swarm-review` repository path and pass `PYTHONPATH="$CSR_HOME"` when invoking `python3 -m core.cli` from outside `CSR_HOME`.

### Step 0: Preflight, Checkout & State Sync

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli preflight \
  --pr <pr-ref> \
  --repo-root <repo-root>
```

Optional flags: `--full` (force `FULL` diff on Round 2+), `--provider <name>` (override SCM provider), `--trust-working-tree-plugin` (allow executing an unverified working-tree `scm.plugin_module` before `base_sha` is fetched), `--keep-worktree` (preserve temp worktree after cleanup), `--out <path>` (override output path).

Read the emitted `preflight.json` (default: `<repo-root>/.csr/runs/pr-<pr_key>/round-<round>/preflight.json`). Record:
- `run_dir`: parent directory of `preflight.json`
- `round`, `mode` (`FULL` or `INCREMENTAL`)
- `pr_info.base_sha`, `pr_info.head_sha`
- `checkout.checkout_path`, `checkout.is_temporary`, `checkout.graph_project_name`, `checkout.keep_worktree`
- `config` (base-branch `.csr/config.json`), `base_rules_md` (base-branch `.csr/rules.md`), `base_noise_memory` (base-branch `.csr/noise-memory.json`)
- `prior_state` (synced `<!-- csr:state -->`, `<!-- csr:finding -->`, and tiered dismissals including `author_disputed_p0`)
- `diff_path` (incremental diff in Round 2+ when available, otherwise `full.diff`) and `full_diff_path`

### Step 1: Graph Indexing & Deterministic Slicing

Run every `codebase-memory-mcp` indexing and query call against `checkout.checkout_path` (never a dirty main branch when `checkout.is_temporary` is `true`).

1. Check index state with `index_status` / `check_index_coverage` for `checkout.graph_project_name`.
2. If missing or stale, run `index_repository` on `checkout.checkout_path` under project name `checkout.graph_project_name` (poll `index_status` if running asynchronously).
3. If `codebase-memory-mcp` is unavailable, run Step 4 cleanup and stop with a clear error. Only run without graph edges if the user explicitly approves degraded directory-proximity slicing by passing `--allow-no-graph` to `core.cli slice` (which records a visible warning in `slices.json` and the PR summary).
4. Call `detect_changes`, `trace_path`, and `query_graph` to inspect blast radius, coupling edges, and change risk (`LOW`, `MEDIUM`, `HIGH`, or `CRITICAL`). For any changed file with `>= 500` diff lines, also call `get_file_outline`.
5. Export coupling metadata and outlines:
   - `<run_dir>/graph_edges.json` — JSON array (or `{"edges": [...]}`) of objects:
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
     Optional field: `"risk_labels": ["auth", "concurrency"]`.
   - `<run_dir>/outlines.json` — JSON object mapping repo-relative file path to outline entries containing `"start_line"` (integer) or `"line"` (write `{}` if no changed file has `>= 500` diff lines):
     ```json
     {
       "src/billing/engine.py": [{"start_line": 120}, {"start_line": 310}]
     }
     ```
6. Run deterministic slicing (always pass `--base-sha <pr_info.base_sha>` so `ignore_patterns` come from the base branch):

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli slice \
  --diff-file <preflight.diff_path> \
  --out <run_dir>/slices.json \
  --graph-edges <run_dir>/graph_edges.json \
  --outlines <run_dir>/outlines.json \
  --repo-root <repo-root> \
  --base-sha <pr_info.base_sha>
```

Confirm `<run_dir>/slices.json` exists and verify `slice_count` and `total_diff_lines` from stdout. Every emitted slice is guaranteed to have `1 <= len(files) <= 10` and `1 <= diff_lines <= 499`. `core.cli slice` exits non-zero if `--graph-edges` is omitted unless `--allow-no-graph` is explicitly passed.

### Step 2: Pass 1 — Parallel Subagent Recall

1. Always create the output directory first so `validate-pass2` succeeds even on zero-slice diffs:

```bash
mkdir -p <run_dir>/pass1
```

2. If `<run_dir>/slices.json` has `"slices": []` (e.g., only ignored/lockfile/binary files or an empty incremental diff), skip Pass 1 dispatch and proceed directly to Step 3 with the empty `<run_dir>/pass1/` directory so Pass 2 still evaluates `prior_updates` and `validate-pass2` completes cleanly.
3. Otherwise, for each slice in `<run_dir>/slices.json`, dispatch one subagent (parallel up to `config.max_concurrency`, default `4`) using `prompts/pass1-slice-reviewer.md`.
4. Give each subagent only:
   - Its single `slice` object from `slices.json`
   - `checkout.checkout_path` and `checkout.graph_project_name`
   - `mode` (`FULL` or `INCREMENTAL`)
   - Output file path: `<run_dir>/pass1/<slice_id>.json`
5. Wait until every slice has written `<run_dir>/pass1/<slice_id>.json` matching the `Pass1Finding` contract (clean slices write `{"slice_id": "<slice_id>", "findings": []}`).

### Step 3: Pass 2 — Filter-Only Adversarial Falsification

1. Dispatch a Pass 2 verifier subagent (using `config.pass2_model` when configured and supported by the host runtime) with `prompts/pass2-adversarial.md`.
2. Give Pass 2:
   - All files in `<run_dir>/pass1/*.json`
   - `preflight.json` (`mode`, `prior_state`, `base_rules_md`, `base_noise_memory`, `checkout`)
   - `checkout.checkout_path` and `checkout.graph_project_name`
   - Output file path: `<run_dir>/pass2/verdicts.json`
3. Pass 2 ONLY emits `CONFIRMED` / `REJECTED` verdicts for `temp_id` entries from `<run_dir>/pass1/*.json` plus `prior_updates` (`"addressed"` or `"still_open"`) for open findings in `prior_state.findings`. Pass 2 NEVER adds new findings.
4. Wait until `<run_dir>/pass2/verdicts.json` is written.

### Step 4: Validate, Publish & Clean Up

1. Validate Pass 2 verdicts, apply deterministic guards, compute score (`1–5`), and evaluate auto-approve policy:

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli validate-pass2 \
  --preflight <run_dir>/preflight.json \
  --pass1-dir <run_dir>/pass1 \
  --verdicts <run_dir>/pass2/verdicts.json \
  --risk-level <LOW|MEDIUM|HIGH|CRITICAL> \
  --out <run_dir>/final.json
```

   `validate-pass2` deterministically:
   - Rejects any `temp_id` absent from Pass 1 (`invented_by_pass2`)
   - Overrides `noise_suppressed`, `implausible_edge_case`, and `out_of_incremental_scope` when `severity == "P0"` (P0 never-suppress and incremental lock break)
   - Suppresses `P2` candidates with `below_strictness_threshold` when `config.strictness == 3`
   - Deduplicates against open (`duplicate`) and dismissed (`already_dismissed`) fingerprints
   - Computes the deterministic `1–5` confidence score (honoring `config.strictness`) and `auto_approve` decision

2. Write `<run_dir>/summary.txt` in concise **Simplified Chinese (简体中文)** Greptile style (keep code identifiers, file paths, and CLI flags verbatim):
   - 1-sentence high-level overview of what the PR changes
   - 2–5 short behavior bullets (`<= 25` Chinese chars each)
   - Optional 1-sentence verification/test note
   - Do **not** include round-by-round changelogs, finding-ID (`F-xxx`) recaps, or CI tables.

   Optionally write `<run_dir>/diagram.mmd` for non-trivial flows only (omit for small diffs): keep to `<= 8` nodes with concise Chinese labels and start with `%%{init: {'theme': 'neutral', 'htmlLabels': false}}%%`.

3. Render Greptile-style Chinese output (`<!-- csr:state ... -->`, concise inline comments for open `in_diff` findings — `P0`/`P1` plus blocking `P2` at `strictness=1` or non-blocking `P2` at default `strictness=2`, `P0`/`P1` only at `strictness=3`, or `### 行内问题` folded fallback when `supports_inline_comments` is `false` — compact `### 问题清单` summary lines with clickable `[▶](url)` jump links falling back to location + ID when `comment_url` is absent, and a separate `<!-- csr:outside-diff version=1 -->` comment with `dismiss <ID>: <reason>` hint), publish via `SCMAdapter`, and run the live-SHA `approve_pr` gate:

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli publish \
  --preflight <run_dir>/preflight.json \
  --final <run_dir>/final.json \
  --summary-text <run_dir>/summary.txt \
  --out <run_dir>/publish.json
```

   Add `--mermaid-file <run_dir>/diagram.mmd` when a diagram was written (and optional `--provider <name>` if overriding `preflight.json`'s recorded provider).

4. **Always clean up** (even if Steps 1–3 or `publish` failed):

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli cleanup \
  --preflight <run_dir>/preflight.json
```

   Then, when `checkout.is_temporary` is `true` and `checkout.keep_worktree` is `false`, call `codebase-memory-mcp`'s `delete_project` for `checkout.graph_project_name`.

## Quick Reference

| Step | Command / Tool | Artifact |
| --- | --- | --- |
| 0. Preflight | `python3 -m core.cli preflight --pr <ref> --repo-root <root>` | `<run_dir>/preflight.json`, `full.diff`, optional `incremental.diff` |
| 1a. Graph | `codebase-memory-mcp`: `index_status`, `check_index_coverage`, `index_repository`, `detect_changes`, `trace_path`, `query_graph`, `get_file_outline` | `<run_dir>/graph_edges.json`, `<run_dir>/outlines.json` |
| 1b. Slice | `python3 -m core.cli slice --diff-file ... --out ... --graph-edges ... [--allow-no-graph] --outlines ... --repo-root ... --base-sha ...` | `<run_dir>/slices.json` (`<= 10` files, `<= 499` diff lines) |
| 2. Pass 1 | Parallel subagents (`prompts/pass1-slice-reviewer.md`) | `<run_dir>/pass1/<slice_id>.json` |
| 3. Pass 2 | Filter-only verifier (`prompts/pass2-adversarial.md`) | `<run_dir>/pass2/verdicts.json` |
| 4a. Validate | `python3 -m core.cli validate-pass2 --preflight ... --pass1-dir ... --verdicts ... --risk-level ... --out ...` | `<run_dir>/final.json` |
| 4b. Publish | `python3 -m core.cli publish --preflight ... --final ... --summary-text ... [--mermaid-file ...] --out ...` | `<run_dir>/publish.json` |
| 4c. Cleanup | `python3 -m core.cli cleanup --preflight ...` + `delete_project(checkout.graph_project_name)` | Temp worktree & graph index removed |

Run `python3 -m core.cli <subcommand> --help` for full flag details.

## Convergence, Dismissal Authority & Scoring

- **Incremental Scope Lock (Round 2+)**: `preflight` sets `mode: "INCREMENTAL"` using `last_reviewed_commit..head_sha` (unless `--full`). Unchanged files/symbols are locked against new `P1`/`P2` findings; reject them with `out_of_incremental_scope`. Do NOT leave "optional follow-up" or `[nit]` comments on untouched code. Only a verified `P0` breaks the lock.
- **Tiered Online Dismissal** (enforced by `preflight`):
  - `P2`: Dismissible by author or reviewer via `👎`, `dismiss <ID>: <reason>`, or silent thread resolve (plain replies such as `"Fixed in <sha>"` do not dismiss).
  - `P1`: Dismissible only via explicit `dismiss <ID>: <reason>` or `👎` paired with a non-empty rejection reply from the same actor. Plain replies (e.g., `"Fixed in <sha>"`, `"Will fix"`) and silent thread resolves keep `P1` open for Pass 2 verification.
  - `P0`: PR author **cannot** self-dismiss `P0`. Author reply / `👎` / `dismiss` sets `author_disputed_p0` (kept visible, blocks `auto_approve`). Clears only when code fix is verified `addressed` or a **non-author reviewer** explicitly dismisses it.
- **Strictness & Deterministic Score (`core/scoring.py`)**: `config.strictness` (default `2`) controls `P2` handling — `1` blocks and posts inline on `in_diff` `P2` (`4/5`), `2` posts concise **non-blocking** inline `P2` comments (score stays `5/5` if no blocking issues remain) with `[▶](url)` links in `### 问题清单` (or folds into `### 行内问题` when `supports_inline_comments` is `false`), and `3` suppresses `P2` (`below_strictness_threshold`). `validate-pass2` computes the deterministic `1–5` score (`P0`/`P1`, including `outside_diff`, always block `5/5`; see `docs/wiki/convergence-scoring-and-rendering.md` for the full score matrix).
- **Auto-Approve Gate (`core/scoring.py` inside `publish`)**: Only triggers `approve_pr` when `score == 5` and live PR checks pass (`auto_approve.enabled`, `supports_approve`, `OPEN` & non-draft, unchanged `head_sha`/`base_branch`, zero `author_disputed_p0`, `risk_level <= max_risk`, and no changed/renamed path in `exclude_paths`).

## Hard Prohibitions

- **Never** run `gh pr view`, `gh pr diff`, `gh pr review`, `gh api`, or direct `git fetch origin pull/...` — always use `python3 -m core.cli`.
- **Never** create ad-hoc worktrees outside `.csr/worktrees/` or review against a dirty local checkout — always use `checkout.checkout_path` from `preflight.json`.
- **Never** skip `core.cli slice`, slice manually by domain, or exceed `10` files / `499` diff lines per slice.
- **Never** skip exporting `<run_dir>/pass1/<slice_id>.json` or collapse Pass 1 and Pass 2 into one pass or 3+ ad-hoc passes.
- **Never** let Pass 2 invent new findings or bypass `validate-pass2`.
- **Never** read `.csr/config.json`, `.csr/rules.md`, or `.csr/noise-memory.json` from the PR head branch / worktree disk — use `preflight.json` and `--base-sha`.
- **Never** leave comments (even tagged `[nit]`, `non-blocking`, or `optional follow-up`) on untouched files for `P1`/`P2` in `INCREMENTAL` mode.
- **Never** post manual `Request Changes` or `Approve` reviews bypassing `core.cli publish`.
- **Never** skip `core.cli cleanup` or `delete_project` on temporary graph indexes.

## Rationalizations to Reject

| Excuse | Reality |
| --- | --- |
| "`gh pr diff` is faster than setting up `core.cli`." | Breaks intranet `SCMAdapter` decoupling, base-branch security loading, and fingerprint state sync. |
| "I'll just create `../review-pr-N` and clean it later." | Leaves stale worktrees outside `.csr/worktrees/` and leaks `codebase-memory-mcp` indexes. `preflight` + `cleanup` + `delete_project` handle lifecycle cleanly. |
| "Grouping by Auth/Billing/API/Migrations is cleaner than `core.cli slice`." | Manual slices silently blow past `<= 10` files / `< 500` diff lines and miss graph-coupled edges. |
| "Adding a 3rd polish pass finds more bugs." | Violates the two-pass architecture; extra unverified passes reintroduce noise and break convergence. |
| "Pass 2 spotted a real bug Pass 1 missed—I'll include it." | Violates filter-only falsification; `validate-pass2` rejects it as `invented_by_pass2`. |
| "I'll just mention untouched-file nits as `[nit / optional follow-up]`." | Breaks Round 2+ convergence. Reject non-P0 untouched-file candidates with `out_of_incremental_scope`, `trivial_nit`, or `speculative_or_intent`. |
| "The PR author reacted 👎 on the P0, so it's dismissed." | Authors cannot self-dismiss `P0`. It stays `author_disputed_p0` and blocks `auto_approve` until fixed or dismissed by a non-author reviewer. |
| "The author silently resolved the P1 thread, so it's resolved." | Silent resolve clears `P2` only. `P1` stays open without `dismiss <ID>: <reason>` or `👎` paired with a rejection reply from the same actor. |

## Red Flags — STOP and Correct Course

- Running any `gh` command or `git worktree add` directly
- Slicing files in prose instead of reading `slices.json`
- Any slice with `> 10` files or `>= 500` diff lines
- Writing a Pass 2 verdict whose `temp_id` is absent from `pass1/*.json`
- Hedging with "optional follow-up" or "non-blocking nit" on untouched code during Round 2+
- Treating an author's `👎` or reply on a `P0` as `dismissed`
- Ending the review without running `core.cli cleanup` and `delete_project`
