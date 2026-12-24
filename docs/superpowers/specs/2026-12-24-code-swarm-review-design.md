# Code Swarm Review — Design Specification

Date: 2026-12-24
Status: Ready for User Approval (Builder Check Completed)
Workspace: `/home/lv5railgun/code/code-swarm-review`

---

## 1. Intent & Why

We are building a **two-skill, graph-backed, strictly converging AI code review system** synthesizing state-of-the-art 2025–2026 engineering practices:
- **Greptile (`v3`–`v6`)**: Code-graph multi-hop detective tracing, narrowly scoped verification agents, model inversion, cross-PR noise memory & clustering, base-branch policy hardening, redesigned summary + separate outside-diff comment, and `5/5` merge readiness.
- **Cursor Bugbot (2026)**: Aggressive recall prompting in agentic discovery paired with strict downstream validation and cross-run deduplication.
- **OpenCodeReview (2026) & Claude Code Review (2026)**: Strict **filter-only falsification** in Pass 2 (Pass 2 can confirm, downgrade, or reject Pass 1 findings—never invent unverified new findings) and reading review rules from the base branch.

All codebase graph intelligence runs locally via **`codebase-memory-mcp`**.

### The Problem Being Solved
1. **Context blindness**: Reviewing raw diffs misses cross-file contract breaks and stale sibling logic while raising false positives that upstream guards already prevent.
2. **Non-convergence**: Even when developers fix every reported issue, re-running a stateless LLM reviewer invents a similar number of fresh nitpicks on unchanged code, so PRs never converge.
3. **Platform lock-in**: Teams operating on internal intranet Git platforms cannot easily reuse GitHub-hardcoded review skills.

### Core Outcomes Required
- **Single-pass high recall, high precision**: Catch real defects on the first pass and aggressively strip trivial/speculative noise.
- **Strict cross-round convergence**: Fixing reported findings drives the unresolved count strictly down across re-reviews without churning new comments on unchanged code, culminating in a deterministic **5/5** score that permits merging.
- **Cross-PR daily learning**: A second daily-scheduled skill mines merged PRs on a target branch to learn from developer adoption, dismissals, replies, and reactions—feeding suppression rules back into future reviews.
- **SCM Platform Decoupling**: Support GitHub out of the box while isolating all Git-hosting interactions behind a pluggable `SCMAdapter` interface for intranet secondary development.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals
1. **Skill 1 (`swarm-review`)**: Two-round graph-sliced PR review skill:
   - Automatic temporary `git worktree` checkout when reviewing another developer's PR (`HEAD != pr.head_sha`), leaving the caller's working tree untouched.
   - Graph indexing & slicing via `codebase-memory-mcp` + deterministic slicer (hard bounds: `<= 10` files and `< 500` diff lines per slice).
   - **Pass 1 (Recall)**: Parallel subagents review one slice each with aggressive recall prompts + multi-hop `codebase-memory-mcp` tracing, exporting structured JSON findings to files.
   - **Pass 2 (Precision / Filter-Only Falsification)**: Reads Pass 1 files, PR thread history, and base-branch repo noise memory to actively disprove weak/unproven/noisy findings. Strictly filter-only (cannot invent new findings).
   - **Greptile-style output & `5/5` merge gate**: Structured PR summary, severity-badged inline comments (`P0`/`P1`/`P2`), separate outside-diff comment, deterministic `0–5` confidence score, and configurable `approve_pr` at `5/5`.
2. **Skill 2 (`review-feedback-sync`)**: Daily scheduled feedback-mining skill:
   - Queries all PRs merged on a target date into a specific target branch.
   - Harvests Skill 1's findings, squash/rebase-safe adoption evidence, explicit dismissals, human replies, and thumbs-up/down reactions.
   - Updates `.csr/noise-memory.json` and the auto-managed block in `.csr/rules.md` while strictly protecting `P0` defect classes from suppression.
3. **Deterministic Python Core & Pluggable SCM Layer (`core/`)**:
   - Standard-library-only Python 3.10+ CLI (`python3 -m core.cli ...`).
   - Built-in GitHub adapter via `gh` CLI (REST + GraphQL).
   - Clean `SCMAdapter` ABC, capability flags, intranet adapter template, external plugin loader, and contract test suite.
4. **TDD-Verified Skills**: Both `SKILL.md` files authored and verified under `writing-skills` discipline (baseline tests, compliance tests, loophole closure).

### Non-Goals (v1)
- No always-on webhook server, cloud backend, or vector embedding database.
- No automatic `git merge` execution (at most configurable `approve_pr` when reaching `5/5`).
- No sandbox runtime execution (e.g., live browser/app runner like Greptile TREX).
- No automated PR creation/pushing from Skill 2 (`create_pr` is out of v1 scope; Skill 2 writes locally and emits a ready-to-use commit/PR message artifact for any external cron wrapper).

### Anti-Goals
- **Non-converging re-reviews**: Generating ~the same number of fresh findings on unchanged code after a developer addresses Round 1 feedback.
- **Subjective 1–10 LLM severity scoring**: Dropping/keeping findings via unverified numeric LLM ratings (proven nearly random by Greptile).
- **Pass 2 inventing new findings**: Violates filter-only falsification and reintroduces unverified noise.
- **Tight GitHub coupling**: Hard-coding `gh` CLI calls or GitHub URLs inside `SKILL.md`, `slicer.py`, `scoring.py`, or `memory.py`.
- **Silencing P0 bugs via noise memory or author self-dismissal**: Learned noise filters or PR-author 👎 reactions must never silently bypass critical security/data-loss/crash findings into an auto-approved `5/5`.

---

## 3. Approaches Considered

### Approach A: Two Skills + Deterministic Python Core CLI + Pluggable SCM Adapter *(Selected)*
- **Design**: Two focused `SKILL.md` files orchestrate agent reasoning (`codebase-memory-mcp` detective queries, Pass 1 slice subagents, Pass 2 filter-only falsification, Skill 2 reply-intent classification), while a zero-dependency Python 3 stdlib CLI (`core/`) handles worktree lifecycle, deterministic slicing (`<= 10` files, `< 500` lines), state/fingerprint parsing, deterministic `0–5` scoring, Greptile Markdown rendering, noise-memory persistence, and pluggable `SCMAdapter` implementations (`github.py` built-in, intranet adapter pluggable).
- **Trade-offs**: Adds a small Python codebase to maintain and requires Python 3 on the execution host; in exchange, guarantees hard slicing/scoring invariants, deterministic convergence, and clean one-file intranet secondary development with automated contract tests.

### Approach B: Pure Markdown Prompt Skills + Platform Docs *(Rejected)*
- **Design**: No Python core; agents compute slice line counts, scores, fingerprints, and API calls ad hoc from prompt instructions.
- **Trade-offs**: Zero code maintenance, but LLMs violate strict 500-line/10-file limits, drift on scoring/fingerprints across rounds (breaking convergence), and scatter platform logic across prose where intranet teams cannot run contract tests.

### Approach C: Dedicated Local MCP Server + Two Thin Skills *(Rejected)*
- **Design**: Package SCM adapters, slicing, scoring, and memory into a new MCP server running alongside `codebase-memory-mcp`.
- **Trade-offs**: Native tool calls inside MCP clients, but raises deployment and maintenance overhead across developer machines and daily cron hosts. Approach A's Python core can be wrapped in an MCP server later if needed.

---

## 4. System Architecture & Repository Layout

```text
code-swarm-review/
├── docs/
│   ├── superpowers/specs/
│   │   └── 2026-12-24-code-swarm-review-design.md
│   └── intranet-adapter-guide.md          # Secondary development guide for internal Git platforms
├── skills/
│   ├── swarm-review/
│   │   ├── SKILL.md                       # Skill 1: Graph-sliced two-round PR review
│   │   └── prompts/
│   │       ├── pass1-slice-reviewer.md    # Subagent contract for Pass 1 (aggressive recall)
│   │       └── pass2-adversarial.md       # Subagent contract for Pass 2 (filter-only falsification)
│   └── review-feedback-sync/
│       ├── SKILL.md                       # Skill 2: Daily merged-PR feedback & noise learning
│       └── prompts/
│           └── classify-feedback.md       # Prompt contract for classifying human replies & outcomes
├── core/
│   ├── __init__.py
│   ├── cli.py                             # Unified CLI: python3 -m core.cli <command>
│   ├── config.py                          # Loads .csr/config.json (base-branch safe for rules & approve policy)
│   ├── models.py                          # Dataclasses & JSON serialization contracts
│   ├── worktree.py                        # Temporary git worktree lifecycle for reviewing arbitrary PRs
│   ├── slicer.py                          # Deterministic graph-aware slicer (<=10 files, <500 lines)
│   ├── scoring.py                         # Deterministic 0-5 scorer & merge-gate evaluator
│   ├── renderer.py                        # Greptile 2026 Markdown renderer + HTML fingerprint codec
│   ├── memory.py                          # .csr/noise-memory.json & .csr/rules.md updater + P0 guard
│   └── scm/
│       ├── __init__.py                    # Provider registry + dynamic external module loader
│       ├── base.py                        # SCMAdapter ABC + SCMCapabilities
│       ├── github.py                      # GitHub adapter via `gh` CLI (REST + GraphQL)
│       └── intranet_template.py           # Copy-and-implement skeleton for intranet Git platform
└── tests/
    ├── test_worktree.py
    ├── test_slicer.py
    ├── test_scoring.py
    ├── test_renderer.py
    ├── test_memory.py
    ├── test_scm_contract.py               # Reusable contract test suite for any SCMAdapter
    └── test_github_adapter.py             # Mocked `gh` subprocess tests
```

### Target Repository State & Configuration (`.csr/` inside reviewed repos)
Committed to the reviewed repository:
- `.csr/config.json`: Per-repo settings (SCM provider, ignore patterns, strictness, `auto_approve`, model routing hints, timezone/branch defaults for Skill 2).
- `.csr/rules.md`: Human-edited coding standards + auto-managed suppression block delimited by `<!-- csr:auto-rules:start -->` and `<!-- csr:auto-rules:end -->`.
- `.csr/noise-memory.json`: Structured cross-PR pattern counters (`shown`, `adopted`, `dismissed`, `ignored`, `thumbs_up`, `thumbs_down`, `status`, `sample_prs`, `rationales`, `processed_findings`).

**Base-branch security rule (Greptile & Claude Code Review pattern)**: During `swarm-review`, `.csr/config.json` (`auto_approve`, `strictness`, `ignore_patterns`), `.csr/rules.md`, and `.csr/noise-memory.json` are always read from the PR's **base branch** (`git show <base_sha>:.csr/...`) so a PR cannot edit `.csr/` to weaken its own review or auto-approve policy.

Ephemeral per-run artifacts (gitignored inside the main repo's `.csr/` so they persist after temporary worktree cleanup):
- `.csr/worktrees/pr-<id>-<short_sha>/` (temporary review checkout, removed on completion unless `--keep-worktree`)
- `.csr/runs/pr-<id>/round-<n>/slices.json`
- `.csr/runs/pr-<id>/round-<n>/pass1/slice-<k>.json`
- `.csr/runs/pr-<id>/round-<n>/pass2/verdicts.json`
- `.csr/runs/pr-<id>/round-<n>/review.md`, `outside_diff.md`, & `inline_comments.json`
- `.csr/feedback/<YYYY-MM-DD>-<branch>.json` & `.csr/reports/<YYYY-MM-DD>-<branch>.md`

---

## 5. Skill 1: `swarm-review` Detailed Design

### 5.1 End-to-End Pipeline

```text
[PR Ref]
   │
   ▼
0. Preflight, Checkout & State Sync
   ├── core.cli scm get-pr -> PRInfo (base_sha, head_sha, author, is_draft, state)
   ├── If local HEAD != pr.head_sha:
   │     adapter.fetch_pr_head(pr_ref, repo_root)
   │     core/worktree.py creates detached temp worktree at .csr/worktrees/pr-<id>-<short_sha>
   ├── Load base-branch .csr/config.json, .csr/rules.md, .csr/noise-memory.json
   ├── core.cli scm list-pr-comments + list-review-threads -> sync prior <!-- csr:state --> & <!-- csr:finding -->
   └── Decide scope: FULL (first review or --full) vs INCREMENTAL (last_sha..head_sha + affected graph)
   │
   ▼
1. Graph Indexing & Deterministic Slicing (inside active review checkout)
   ├── codebase-memory-mcp: check_index_coverage / index_repository (async: true + status polling if large)
   ├── codebase-memory-mcp: detect_changes + trace_path / query_graph (file & symbol edges + risk labels)
   └── core.cli slice: pack into slices with HARD invariants (<=10 files AND <500 diff lines)
   │
   ▼
2. Pass 1 — Parallel Subagent Recall (保召回, Cursor Bugbot + Greptile v3/v5 pattern)
   ├── Dispatch 1 subagent per slice (parallel, bounded concurrency)
   ├── Aggressive recall prompt + multi-hop codebase-memory-mcp detective queries
   └── Export structured JSON per slice -> .csr/runs/pr-<id>/round-<n>/pass1/slice-<k>.json
   │
   ▼
3. Pass 2 — Filter-Only Adversarial Falsification (保准确, OpenCodeReview + Greptile v6 pattern)
   ├── Merge & dedup all Pass 1 JSON files
   ├── Load: prior PR threads/comments + base-branch .csr/rules.md + .csr/noise-memory.json
   ├── Filter-only falsification using codebase-memory-mcp (optional opposing model; NEVER invents new findings)
   ├── Re-verify touched prior still_open findings (ADDRESSED vs STILL_OPEN)
   └── Export verdicts -> .csr/runs/pr-<id>/round-<n>/pass2/verdicts.json
   │
   ▼
4. Deterministic Scoring, Rendering, Publishing & Cleanup
   ├── core.cli score   -> 0-5 Confidence Score + merge-gate decision
   ├── core.cli render  -> Greptile-style Summary + Inline Comments + Outside-Diff Comment + HTML fingerprints
   ├── core.cli publish -> Post via active SCMAdapter (+ approve_pr if 5/5 & policy passes)
   └── Cleanup temporary worktree & temporary codebase-memory-mcp project index (unless --keep-worktree)
```

### 5.2 Temporary Review Checkout (`core/worktree.py`)
- **In-place fast path**: If the current repository's `HEAD == pr.head_sha` (and working tree is clean on tracked files), review directly in place with zero worktree overhead.
- **Arbitrary PR review path (User-selected Option B)**: If `HEAD != pr.head_sha` (e.g., developer on `main` reviewing a teammate's PR):
  1. Call `adapter.fetch_pr_head(pr_ref, repo_root)` (GitHub fetches `refs/pull/<num>/head` into a temporary ref `refs/csr/pr-<num>`; intranet adapters implement their platform's PR/MR refspec or fall back to fetching `head_branch`).
  2. Create a temporary detached `git worktree` at `<repo_root>/.csr/worktrees/pr-<id>-<short_sha>` (and ensure `.csr/worktrees/` is gitignored).
  3. Index that worktree directory in `codebase-memory-mcp` under a dedicated project name (`<repo>-csr-pr-<id>`).
  4. Write all `.csr/runs/` artifacts into the **main repo root**, never inside the disposable worktree.
  5. In a `finally` cleanup step (unless `--keep-worktree` is passed), remove the temporary `git worktree` (`git worktree remove --force`), prune the temporary ref, and call `codebase-memory-mcp`'s `delete_project` on `<repo>-csr-pr-<id>` so temp indexes don't accumulate.

### 5.3 Hard Slicing Rules (`core/slicer.py`)
1. **Strict Bounds**:
   - `len(slice.files) <= 10`
   - `slice.diff_lines < 500` (measured as added `+` plus deleted `-` lines in the slice's diff hunks; graph context is attached as compact symbol/caller/callee references so Pass 1 subagents fetch full code on demand via `get_code_snippet`).
2. **Ignore Filtering**: Skip paths matching base-branch `.csr/config.json` `ignore_patterns` (defaults: lockfiles, generated files, vendored deps, minified assets, binaries).
3. **Graph-Coupled Grouping**:
   - Build an undirected weighted file-coupling graph from `codebase-memory-mcp` (`detect_changes` blast radius + `CALLS`/`IMPORTS`/`USES` edges from `query_graph`/`trace_path`).
   - Pack strongly connected / coupled changed files into the same slice first (greedy component-aware bin-packing), falling back to directory proximity for uncoupled files.
4. **Single-File Overflow Split**:
   - If any single changed file has `>= 500` diff lines, split it into contiguous hunk groups (aligned to function/class ranges from `get_file_outline` when available) so every resulting sub-slice strictly obeys `< 500` lines. If a single indivisible hunk exceeds 500 lines (e.g., a large newly added file), split at function/line boundaries with a small overlap note and mark `oversized_hunk: true`.
5. **No-Graph Safety**: If `codebase-memory-mcp` is unavailable, fail loudly by default (requiring `--allow-no-graph` to fall back to directory-proximity slicing, displaying a warning in the PR summary).

### 5.4 Pass 1: Parallel Subagent Recall (`pass1/slice-<k>.json`)
Each slice subagent receives:
- Only its assigned slice diff hunks + compact graph neighborhood metadata (changed symbols, callers, callees, risk labels).
- **Aggressive recall guidance (Cursor Bugbot pattern)**: Investigate every suspicious behavior across multi-hop callers/callees via `codebase-memory-mcp` (`trace_path`, `search_graph`, `get_code_snippet`) and emit concrete bug hypotheses rather than prematurely dropping borderline bugs—Pass 2 will handle strict falsification.
- Defect taxonomy (strictly excludes pure formatting/linting and praise):
  - `P0` (Critical): Security vulnerabilities, auth/permission bypass, data loss/corruption, crashes/panics, deadlocks/races, broken build/runtime.
  - `P1` (High): Functional bugs, logic/boundary errors, broken caller contracts (including `outside_diff` callers), missing error/null handling on reachable paths, missing input validation.
  - `P2` (Medium): Concrete performance regressions (e.g., N+1 queries), resource leaks, clear maintainability hazards with concrete failure modes.

Required JSON schema per finding in `pass1/slice-<k>.json`:
```json
{
  "slice_id": "slice-01",
  "findings": [
    {
      "temp_id": "S01-01",
      "file": "src/auth/middleware.py",
      "start_line": 42,
      "end_line": 55,
      "severity": "P1",
      "category": "concurrency",
      "title": "Concurrent token refresh race condition",
      "claim": "Two simultaneous expired-token requests both invoke refresh_token() and invalidate each other's session.",
      "trigger_scenario": "Client sends parallel API calls after access token expiry.",
      "evidence_symbols": ["auth.middleware.verify", "auth.session.refresh_token"],
      "suggested_fix": "Guard refresh_token() with a per-session lock or single-flight deduplication.",
      "diff_scope": "in_diff"
    }
  ]
}
```

### 5.5 Pass 2: Filter-Only Adversarial Falsification (`pass2/verdicts.json`)
Combining OpenCodeReview's **filter-only falsification** with Greptile `v3`/`v6`'s **graph-backed evidence verification**:
- **Strict Filter-Only Rule**: Pass 2 may ONLY `CONFIRM`, adjust severity (`P0`/`P1`/`P2`), or `REJECT` candidates emitted by Pass 1, plus re-verify previously `open` findings. Pass 2 MUST NEVER invent brand-new findings.
- **Optional Model Inversion**: `.csr/config.json` allows configuring a distinct model for Pass 2 when supported by the host harness.
- **Burden of Proof**: For every Pass 1 candidate, Pass 2 actively attempts to **disprove** it using `codebase-memory-mcp` and source files, assigning one verdict:
  - `CONFIRMED`: Concrete trigger path verified against actual callers/types/guards; assigned stable fingerprint `fp = sha256(file + normalized_symbol + category + core_claim_slug)[:12]`.
  - `REJECTED` with mandatory reason code:
    - `upstream_guarded`: Caller, schema, type system, or middleware already prevents the failure.
    - `factually_incorrect`: Misread code or symbol behavior.
    - `speculative_or_intent`: Depends on guessing author intent ("if you meant X...") or hypothetical future drift without current defect.
    - `trivial_nit`: Style, naming preference, non-critical comment/doc suggestion.
    - `noise_suppressed`: Matches active base-branch `.csr/noise-memory.json` or `.csr/rules.md` ignore rule (**blocked if verified `P0`**).
    - `already_dismissed`: Matches an authorized dismissal on this PR.
    - `out_of_incremental_scope`: Incremental re-review finding on unchanged code/symbols that is not a verified `P0`.
    - `duplicate`: Duplicate of another confirmed finding (or an already-open finding from a prior round).

### 5.6 Online Dismissal Authority & Cross-Round Convergence
*(Aligned with Greptile's security-hardened Auto-Approve + convergence design; our calls below are explicitly marked for user review.)*

1. **Incremental Scope Locking**: On Round `N >= 2` of the same PR, only `last_reviewed_commit..head_sha` plus symbols directly connected in `codebase-memory-mcp` (`depth=1..2` blast radius of the new fix commits) are sliced for Pass 1. Unchanged slices are locked against new `P1`/`P2` comments (only verified `P0` misses/regressions break the lock; `--full` overrides).
2. **Tiered Online Dismissal Authority**:
   - **Ways to signal dismissal online**:
     - Inline thread: 👎 reaction, or reply explaining why it won't be fixed / is intentional, or thread resolved.
     - Grouped comments (Outside-Diff comment or platforms with `supports_inline_comments=False`): reply anywhere in the PR with `dismiss <ID>: <reason>` (e.g., `dismiss F-003: handled by API gateway`).
   - **Authority rules by severity**:
     - **`P2` (Medium)**: PR author (or any reviewer) can dismiss via 👎, reply, or silent thread resolve -> moves to `dismissed` and clears from unresolved set.
     - **`P1` (High)**: PR author (or any reviewer) can dismiss via **explicit rationale reply** (or 👎 + reply); silent thread resolve with *no* reply on unchanged code keeps `P1` as `still_open` so accidental clicks don't hide bugs.
     - **`P0` (Critical)**: **PR author CANNOT self-dismiss `P0` into an auto-approved `5/5`**. A `P0` clears only if (a) code is modified and Pass 2 verifies it `addressed`, OR (b) a **non-author reviewer** explicitly dismisses/overrides it (`dismiss F-xxx: <reason>` or 👎 + reply). If the PR author disputes a `P0` without code fix, its status becomes `author_disputed_p0` (kept visible, withholds `auto_approve`, requires human sign-off).
3. **Round 2+ Thread Update Policy (Our Call)**: On Round 2+, `swarm-review` updates the PR summary comment (moving fixed items out of `Findings` into `Resolved: X/Y`) and does **not** spam automated replies onto old inline threads (keeping the `SCMAdapter` surface minimal and avoiding bot noise).
4. **Deterministic Scoring (`core/scoring.py`)**:
   - **Outside-Diff Rule**: Confirmed **`P0` and `P1` `outside_diff`** findings (e.g., broken unmodified callers discovered via `codebase-memory-mcp`) **DO count** toward the score and block `5/5`. Confirmed **`P2` `outside_diff`** findings are **advisory only** (posted in the Outside-Diff comment without reducing the score).

| Unresolved Blocking Findings (`in_diff` P0/P1/P2 + `outside_diff` P0/P1) | Confidence Score | Verdict | Merge Gate |
|---|---|---|---|
| `>= 2` P0, or critical security/data-loss P0 | `1/5` | Critical problems — major rethink needed | Blocked |
| `1` P0 (incl. `author_disputed_p0`), or `>= 3` P1 | `2/5` | Significant bugs — needs rework | Blocked |
| `1–2` P1 (0 P0) | `3/5` | Implementation issues — address feedback first | Blocked |
| `>= 1` `in_diff` P2 (0 P0, 0 P1) | `4/5` | Minor polish needed — small fixes recommended | Blocked (strict 5/5 gate) |
| `0` blocking unresolved findings | **`5/5`** | **Production ready — merge allowed** | **Allowed** |

### 5.7 Greptile-Style Output & Auto-Approve Guards (`core/renderer.py`)
1. **Top-Level PR Summary Comment** (edited in place if `supports_comment_edit=True`, else posted as new comment):
   - `Confidence Score: X/5` + one-line verdict (`Production ready — merge allowed` at `5/5`).
   - `Findings` list sorted `P0` -> `P1` -> `P2` with links to inline/outside-diff comments; replaced by `What we checked` (slices & graph coverage) when `5/5`.
   - Concise `Summary` of PR changes.
   - Optional Mermaid diagram (`sequenceDiagram` / `erDiagram` / `classDiagram` / `flowchart` — omitted for small/trivial diffs).
   - Compact footer: `Reviews (N)` | `Last reviewed commit: <short_sha>` | `Resolved: X/Y`.
   - Hidden metadata:
     ```html
     <!-- csr:state version=1 round=2 commit=<full_sha> score=4/5 open=F-002 -->
     ```
2. **Inline Comments** (for new confirmed `in_diff` findings):
   - Badge (`**[P0 Critical]**` / `**[P1 High]**` / `**[P2 Medium]**`) + category + evidence/impact + `suggestion` block (degraded to fenced code block when `supports_suggestions=False`).
   - Hidden fingerprint:
     ```html
     <!-- csr:finding version=1 id=F-002 fp=a1b2c3d4e5f6 severity=P1 category=concurrency scope=in_diff round=1 -->
     ```
3. **Dedicated Outside-Diff Comment** (Greptile 2026-09 style):
   - Posted/updated via `post_pr_comment` whenever confirmed `outside_diff` findings exist, carrying `<!-- csr:outside-diff version=1 -->` and per-item `<!-- csr:finding ... scope=outside_diff -->` tags, plus a one-line hint that any item can be dismissed via `dismiss <ID>: <reason>`.
4. **Auto-Approve Guards (`auto_approve` in base-branch `.csr/config.json`)**:
   - `enabled`: default `true` (configurable to `false` for comment-only mode).
   - `max_risk`: evaluated against `codebase-memory-mcp`'s `detect_changes` / `trace_path` risk classification (`LOW` < `MEDIUM` < `HIGH` < `CRITICAL`). **Default: `"CRITICAL"`** (meaning any clean `5/5` PR not hitting `exclude_paths` is approved, matching Greptile's "uncapped ceiling" and the user's requirement that `5/5` permits merge; teams can optionally tighten `max_risk` to `"LOW"`/`"MEDIUM"`/`"HIGH"`).
   - `exclude_paths`: glob list (default `[]`; e.g., `["src/auth/**", "db/migrations/**"]`) that always withhold auto-approval and require human approval even at `5/5`.
   - Always withholds `approve_pr` if: PR is draft/closed/merged, `head_sha` moved after review started, any `author_disputed_p0` exists, or `capabilities().supports_approve == False`.

---

## 6. Skill 2: `review-feedback-sync` Detailed Design

### 6.1 Purpose & Daily Trigger
Invoked daily via cron / scheduler:
```text
Parameters: --target-branch <branch> [--date YYYY-MM-DD] [--provider <name>]
```
*(Design call: v1 strictly writes updated `.csr/` files locally and generates a ready-to-use commit message / PR summary artifact at `.csr/reports/<date>-<branch>.commit-msg.txt`; any git push/PR creation is left to the user's cron wrapper so `SCMAdapter` stays focused and never pushes unexpectedly.)*

### 6.2 Three-Step Sync Flow
1. **Harvest (`core.cli sync-fetch`)**:
   - Calls `adapter.list_merged_prs(target_branch, start_of_day, end_of_day)`.
   - For each merged PR, pulls `list_pr_comments(pr_id)` and `list_review_threads(pr_id)` to extract all comments carrying `<!-- csr:finding ... -->`, along with reactions (`+1`/`-1` with actor logins if available), resolution state, and all human replies (including `dismiss <ID>: ...` commands).
   - **Squash/Rebase-Safe Adoption Check**:
     - `PRInfo` records both the PR's final `head_sha` (last commit on the PR before merge) and `merge_commit_sha`.
     - To test whether the author actually fixed a finding between `reviewed_commit` (recorded in the finding's round `csr:state`) and merge, `sync-fetch` compares `reviewed_commit..pr.head_sha` via `adapter.get_pr_diff(pr_ref, base_sha=reviewed_commit, head_sha=pr.head_sha)` — **never** diffing `reviewed_commit..merge_commit_sha` directly (which would pull in unrelated commits from `target_branch` on squash/rebase merges).
     - If `reviewed_commit` was rewritten by force-push/rebase and is no longer reachable, fall back to comparing the final PR diff (`base_sha..head_sha` or `merge_commit_sha^..merge_commit_sha`) around the flagged file/lines against the original finding's code claim (passing the final hunk excerpt to the Classify agent).
   - Writes raw daily harvest to `.csr/feedback/<YYYY-MM-DD>-<branch>.json`.
2. **Classify (Agent Step)**:
   - Classifies each harvested finding into:
     - `ADOPTED`: Code fixed in line with finding and/or 👍 / positive reply.
     - `DISMISSED_EXPLICIT`: 👎 reaction and/or human reply rejecting the suggestion ("by design", "won't fix", "not needed").
     - `DISPUTED_FALSE_POSITIVE`: Human reply explaining a factual error in the review.
     - `IGNORED_IMPLICIT`: PR merged without touching flagged lines and without explicit reply.
   - Extracts normalized pattern key (`category`, `path_glob`, `pattern_slug`, `summary`, `human_rationale`).
3. **Update Memory & Digest (`core.cli memory update`)**:
   - Idempotently merges outcomes into `.csr/noise-memory.json` (keyed by `pr_id + finding_id`, so re-running a date never double-counts).
   - **Suppression Promotion Thresholds** (configurable in `.csr/config.json`):
     - Non-P0 pattern promoted to `status: "suppressed"` when `dismissed + thumbs_down >= 3` OR (`ignored >= 5` and `adopted == 0`).
     - Auto-re-enabled if subsequent `adopted` count overtakes dismissals.
     - **P0 Never-Suppress Guard**: `P0` categories are **never** promoted to `suppressed`; `DISPUTED_FALSE_POSITIVE` on `P0` is logged under `false_positive_calibration` so Pass 2 learns which upstream guards to verify without silencing security/crash detection.
   - Regenerates the `<!-- csr:auto-rules:start --> ... <!-- csr:auto-rules:end -->` section in `.csr/rules.md` without touching human-authored sections.
   - Writes daily digest `.csr/reports/<YYYY-MM-DD>-<branch>.md` (merged PRs, total findings, adoption rate %, dismissal rate %, top false-positive causes, newly promoted rules) + `.csr/reports/<YYYY-MM-DD>-<branch>.commit-msg.txt`.

---

## 7. SCM Decoupling & Intranet Secondary Development Contract

### 7.1 Complete `SCMAdapter` Interface (`core/scm/base.py`)

```python
@dataclass(frozen=True)
class SCMCapabilities:
    supports_inline_comments: bool = True
    supports_suggestions: bool = True
    supports_reactions: bool = True
    supports_thread_resolution: bool = True
    supports_comment_edit: bool = True
    supports_approve: bool = True

class SCMAdapter(ABC):
    @abstractmethod
    def capabilities(self) -> SCMCapabilities: ...

    @abstractmethod
    def get_pr(self, pr_ref: str) -> PRInfo: ...
    # PRInfo includes: id, number, title, body, url, state, is_draft,
    # author_login, base_branch, head_branch, base_sha, head_sha,
    # merge_commit_sha, merged_at

    @abstractmethod
    def fetch_pr_head(self, pr_ref: str, repo_root: str) -> str: ...
    # Fetches PR head commit into local git repo (e.g. refs/csr/pr-<id>) and returns full head_sha.

    @abstractmethod
    def get_pr_diff(
        self, pr_ref: str, base_sha: str | None = None, head_sha: str | None = None
    ) -> str: ...
    # Returns unified diff for the full PR (when base/head omitted) or commit range base_sha..head_sha.

    @abstractmethod
    def list_pr_comments(self, pr_ref: str) -> list[PRComment]: ...
    # Top-level PR/issue comments (carries id, author_login, body, created_at, reactions).
    # Used for <!-- csr:state -->, <!-- csr:outside-diff -->, and `dismiss <ID>: <reason>` commands.

    @abstractmethod
    def list_review_threads(self, pr_ref: str) -> list[ReviewThread]: ...
    # Inline review threads (carries id, path, line, start_line, is_resolved, is_outdated,
    # and comments with author_login, body, reactions including actor_logins when available).

    @abstractmethod
    def post_pr_comment(
        self, pr_ref: str, body: str, existing_comment_id: str | None = None
    ) -> str: ...
    # Posts (or updates if existing_comment_id & supports_comment_edit) a top-level PR comment.
    # Used for both PR Summary and dedicated Outside-Diff comment.

    @abstractmethod
    def post_inline_comments(
        self, pr_ref: str, commit_sha: str, comments: list[InlineComment]
    ) -> list[str]: ...
    # Posts line-level review comments (falls back to grouped post_pr_comment if supports_inline_comments=False).

    @abstractmethod
    def approve_pr(self, pr_ref: str, commit_sha: str, body: str = "") -> None: ...

    @abstractmethod
    def list_merged_prs(
        self, target_branch: str, since_iso: str, until_iso: str
    ) -> list[PRInfo]: ...
```

### 7.2 Graceful Degradation Matrix for Intranet Platforms
- `supports_reactions = False`: Relies on replies (`dismiss <ID>: ...`) and commit-diff adoption/ignore signals.
- `supports_thread_resolution = False`: Relies on replies + commit diffs + `csr:state` history.
- `supports_inline_comments = False`: `renderer.py` folds inline findings into grouped file-and-line sections inside the PR summary comment (preserving `<!-- csr:finding ... -->` tags), and authors dismiss individual findings via `dismiss <ID>: <reason>`.
- `supports_suggestions = False`: Replaces GitHub ```` ```suggestion ```` blocks with standard language-tagged diff/code blocks.
- `supports_comment_edit = False`: Posts a new top-level comment per round; `state-sync` reads the latest comment containing `<!-- csr:state ... -->`.
- `supports_approve = False`: Skips `approve_pr` cleanly while still publishing the `5/5` merge-ready verdict.

### 7.3 Zero-Fork Plugin Loading
In `.csr/config.json`:
```json
{
  "scm": {
    "provider": "github",
    "plugin_module": null,
    "options": {}
  }
}
```
Intranet teams can either copy `core/scm/intranet_template.py` into `core/scm/<company>.py` OR point `"plugin_module": "internal_csr_adapter:IntranetAdapter"` (loaded via `importlib`) without forking `code-swarm-review`.

### 7.4 Contract Test Suite (`tests/test_scm_contract.py`)
Reusable unittest/pytest contract suite verifying any `SCMAdapter` implementation on:
- `PRInfo` normalization (`author_login`, `base_sha`, `head_sha`, `merge_commit_sha`, `is_draft`)
- `fetch_pr_head` + `get_pr_diff` (full & incremental commit pairs)
- Top-level & inline fingerprint round-trip (`<!-- csr:state ... -->`, `<!-- csr:finding ... -->`)
- `list_merged_prs` branch & date-window filtering
- Capability degradation behavior

---

## 8. Summary of Decisions & Design Calls

### Confirmed by User
- **Two skills**: `swarm-review` (graph-sliced two-round PR review) + `review-feedback-sync` (daily merged-PR feedback & noise learning on a target branch).
- **Approach A**: Two skills + deterministic Python stdlib core + pluggable `SCMAdapter`.
- **Graph engine & hard slice bounds**: `codebase-memory-mcp`; `<= 10` files and `< 500` lines per slice.
- **Arbitrary PR checkout (Option B)**: Automatically fetch PR head and create a temporary `git worktree` when `HEAD != pr.head_sha`, leaving the developer's working tree untouched.
- **SOTA Greptile-aligned policies**: Adopt Greptile / industry-leading practices for dismissal security, outside-diff gating, filter-only falsification, and base-branch config hardening.

### Design Calls Made by Us (Please Check While Reviewing)
1. **500-line slice metric**: Counts **changed diff lines** (`+` and `-`) per slice; graph context is attached as compact symbol/caller/callee references fetched on demand via `get_code_snippet`.
2. **Pass 2 strict filter-only falsification**: Pass 2 can only confirm, adjust severity, or reject Pass 1 findings (never invent new findings), following OpenCodeReview (2026).
3. **Tiered dismissal authority**: `P2` dismissible by author/reviewer (👎/reply/resolve); `P1` dismissible with explicit rationale reply; **`P0` cannot be self-dismissed by the PR author** to trigger `auto_approve` (must be fixed or dismissed by a non-author reviewer).
4. **Outside-diff scoring**: Confirmed `outside_diff` `P0`/`P1` findings count toward the `0–5` score and block `5/5`; `outside_diff` `P2` findings are advisory only.
5. **Grouped-comment per-finding dismissal**: Supported universally via `dismiss <ID>: <reason>` reply syntax (works on Outside-Diff comments and intranet platforms lacking inline comments/reactions).
6. **Round 2+ thread updates**: Updates only the PR summary comment (no automated bot replies onto old inline threads), keeping `SCMAdapter` small and PR timelines clean.
7. **Squash/rebase-safe adoption diff**: Skill 2 diffs `reviewed_commit..pr.head_sha` (never `reviewed_commit..merge_commit_sha`), falling back to final PR diff hunk comparison if force-pushed.
8. **Base-branch config & `auto_approve` defaults**: `.csr/config.json`, `.csr/rules.md`, and `.csr/noise-memory.json` are read from `base_sha` during review; `auto_approve.enabled` defaults to `true` and `auto_approve.max_risk` (from `codebase-memory-mcp` risk classification) defaults to `"CRITICAL"` so any clean `5/5` PR outside `exclude_paths` gets approved.
9. **Skill 2 write scope**: v1 writes `.csr/` updates locally plus a prepared `.commit-msg.txt` artifact; git commit/push/PR creation is left to the user's cron wrapper (`create_pr` omitted from `SCMAdapter` v1).

---

## 9. What's Left to the Builder

- Exact CLI `argparse` flag ergonomics and JSON file layouts inside `.csr/runs/`.
- Internal bin-packing heuristic details inside `core/slicer.py` (so long as all hard invariants and graph-coupling priorities pass tests).
- Exact `gh api` GraphQL query pagination implementation in `core/scm/github.py`.
- Exact TDD pressure scenarios, baseline runs, and wording micro-tests when authoring `skills/swarm-review/SKILL.md` and `skills/review-feedback-sync/SKILL.md` under `writing-skills`.
