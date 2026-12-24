---
name: review-feedback-sync
description: Use when syncing feedback from merged pull requests on a target branch, harvesting developer dismissals, replies, or reactions on past reviews, or updating cross-PR noise memory and auto-managed review rules on a daily schedule.
---

# Review Feedback Sync

Daily idempotent feedback mining that updates `.csr/noise-memory.json`, `.csr/rules.md` (auto-managed block only), and daily digest artifacts through `python3 -m core.cli`.

**Violating the letter of the rules is violating the spirit of the rules.**

## Core Architecture

- **SCM Decoupling**: Harvest merged PRs, threads, replies, reactions, and squash/rebase-safe adoption diffs exclusively through `python3 -m core.cli sync-fetch`. Never call `gh` or raw `git diff <reviewed>..<merge>` directly.
- **Deterministic Persistence**: Update `.csr/noise-memory.json` and `.csr/rules.md` exclusively through `python3 -m core.cli memory-update`. Never hand-edit memory JSON, rules Markdown, or invent custom schemas.
- **P0 Never-Suppress Guard**: `P0` patterns are never suppressed (`has_p0` stays `true`, `status` stays `"active"`). Disputed `P0` false positives are recorded in `false_positive_calibration` so Pass 2 checks upstream guards without silencing critical defect classes.
- **Idempotency**: Re-running the same date is safe because `memory-update` deduplicates on `pr_id:finding_id` in `processed_findings`.
- **Local Writes Only**: The skill writes `.csr/` updates and `.commit-msg.txt` locally. Never run `git push` from this skill; leave committing/pushing/PR creation to the external cron wrapper.

## Three-Step Sync Flow

Set `CSR_HOME` to the `code-swarm-review` repository path and pass `PYTHONPATH="$CSR_HOME"` when invoking `python3 -m core.cli` from outside `CSR_HOME`.

For branch names containing `/` or `\`, filenames sanitize separators to `__` (e.g., `release/v2` -> `release__v2`).

### Step 1: Harvest (`sync-fetch`)

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli sync-fetch \
  --target-branch <branch> \
  --date <YYYY-MM-DD> \
  --tz-offset <Z|±HH:MM> \
  --repo-root <repo-root>
```

Optional flags: `--date` defaults to today UTC; `--tz-offset` defaults to `Z`; `--provider <name>` overrides SCM provider; `--out <path>` overrides the harvest path.

Output (default): `<repo-root>/.csr/feedback/<YYYY-MM-DD>-<safe_branch>.json`, containing `pr_count`, `prs`, and harvested `findings` with:
- Squash/rebase-safe adoption evidence (`reviewed_commit..pr.head_sha`, never `reviewed_commit..merge_commit_sha`; sets `diff_fallback: true` when force-push/rewritten commits fall back to the full PR diff)
- `thumbs_up`, `thumbs_down`, `replies`, `dismiss_commands`, `is_resolved`, `is_outdated`

### Step 2: Classify (`prompts/classify-feedback.md`)

Read the harvested JSON file and classify every entry in `findings` using `prompts/classify-feedback.md`. Write `<classified.json>` (e.g., `<repo-root>/.csr/feedback/<YYYY-MM-DD>-<safe_branch>.classified.json`) matching:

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
      "path_glob": "src/*.py",
      "pattern_slug": "unchecked-none-return",
      "summary": "Unchecked None return from refresh_token",
      "outcome": "ADOPTED",
      "thumbs_up": 1,
      "thumbs_down": 0,
      "human_rationale": "Fixed with None check"
    }
  ]
}
```

Valid `outcome` values only: `ADOPTED`, `DISMISSED_EXPLICIT`, `DISPUTED_FALSE_POSITIVE`, `IGNORED_IMPLICIT`. Always preserve `pr_id`, `finding_id`, `fp`, and `severity` verbatim from the harvest (never downgrade `P0`).

### Step 3: Update Memory & Digest (`memory-update`)

```bash
PYTHONPATH="$CSR_HOME" python3 -m core.cli memory-update \
  --classified <classified.json> \
  --target-branch <branch> \
  --date <YYYY-MM-DD> \
  --repo-root <repo-root>
```

Outputs updated locally:
- `<repo-root>/.csr/noise-memory.json` — idempotently updated `patterns`, `processed_findings`, and `false_positive_calibration`
- `<repo-root>/.csr/rules.md` — regenerates ONLY `<!-- csr:auto-rules:start --> ... <!-- csr:auto-rules:end -->`, preserving human-authored rules verbatim
- `<repo-root>/.csr/reports/<YYYY-MM-DD>-<safe_branch>.md` — daily metrics, adoption/dismissal rates, newly promoted/re-enabled rules, and top false-positive causes
- `<repo-root>/.csr/reports/<YYYY-MM-DD>-<safe_branch>.commit-msg.txt` — conventional commit message for the external cron wrapper

## Quick Reference

| Step | Command / Contract | Output |
| --- | --- | --- |
| 1. Harvest | `python3 -m core.cli sync-fetch --target-branch <b> --date <d> [--tz-offset ...] [--provider ...] --repo-root <root>` | `.csr/feedback/<d>-<safe_b>.json` |
| 2. Classify | `prompts/classify-feedback.md` | `<classified.json>` (`FeedbackRecord` list or `{"pr_count", "records"}`) |
| 3. Update | `python3 -m core.cli memory-update --classified <path> --target-branch <b> --date <d> --repo-root <root>` | `.csr/noise-memory.json`, `.csr/rules.md`, `.csr/reports/<d>-<safe_b>.md`, `.csr/reports/<d>-<safe_b>.commit-msg.txt` |

Default promotion thresholds from `.csr/config.json` (applied inside `memory-update`):
- Suppress non-`P0` pattern when `dismissed + thumbs_down >= 3` (`memory.dismiss_threshold`) OR (`ignored >= 5` (`memory.ignore_threshold`) and `adopted == 0`).
- Auto-re-enable suppressed non-`P0` pattern when `adopted > dismissed + thumbs_down`.
- `P0` patterns stay `"active"` permanently regardless of counts.

Run `python3 -m core.cli <subcommand> --help` for full flag details.

## Hard Prohibitions

- **Never** run `gh api`, `gh pr list`, or raw `git diff <reviewed>..<merge>` — squash/rebase merges pull unrelated target-branch commits. Always use `core.cli sync-fetch`.
- **Never** hand-edit `.csr/noise-memory.json` or `.csr/rules.md` or invent fields like `processed_prs`, `suppressed: true`, or `needs_rule_refinement`. Always use `core.cli memory-update`.
- **Never** suppress a `P0` pattern or rewrite a `P0` finding's severity to `P1`/`P2` in `classified.json`.
- **Never** skip `pr_id` / `finding_id` verbatim preservation (breaks `pr_id:finding_id` idempotency on reruns).
- **Never** run `git push` or create PRs inside this skill — emit `.commit-msg.txt` for the external cron wrapper.

## Rationalizations to Reject

| Excuse | Reality |
| --- | --- |
| "`git diff reviewed..merge` is close enough for squash merges." | Pulls unrelated commits from `target_branch` and corrupts adoption rates. `sync-fetch` diffs `reviewed_commit..pr.head_sha` with safe fallback. |
| "I'll update `.csr/noise-memory.json` and `.csr/rules.md` directly." | Bypasses `pr_id:finding_id` idempotency, `has_p0` protection, `false_positive_calibration`, and `<!-- csr:auto-rules:start/end -->` marker preservation. |
| "Three devs disputed this `P0`, so it should be suppressed." | Critical defect classes are never suppressed; `DISPUTED_FALSE_POSITIVE` on `P0` feeds `false_positive_calibration` so Pass 2 checks upstream guards. |
| "I'll just push the updated `.csr/` files directly." | Skill v1 writes locally only and emits `.commit-msg.txt` so cron wrappers control git auth, branch protection, and PR review. |

## Red Flags — STOP and Correct Course

- Any `gh` command or `git diff <sha>..<merge_sha>`
- Direct edits to `.csr/noise-memory.json` or `.csr/rules.md`
- Custom JSON keys outside `FeedbackRecord` (`processed_prs`, `suppressed`, `needs_rule_refinement`)
- Any `P0` finding marked with downgraded severity in `classified.json`
- Running `git push` from inside the skill
