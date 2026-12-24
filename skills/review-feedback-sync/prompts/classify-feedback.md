# Feedback Classification Contract

Classify every harvested finding from `.csr/feedback/<YYYY-MM-DD>-<safe_branch>.json` into a `FeedbackRecord` JSON file consumable by `python3 -m core.cli memory-update`.

## Inputs You Receive

- Harvest file written by `python3 -m core.cli sync-fetch`:
  - `pr_count`: integer number of merged PRs in the date window
  - `findings`: array of harvested entries containing `pr_id`, `finding_id`, `fp`, `severity`, `category`, `diff_scope`, `round`, `reviewed_commit`, `diff_fallback`, `file`, `start_line`, `end_line`, `is_resolved`, `is_outdated`, `comment_body`, `thumbs_up`, `thumbs_down`, `replies`, `dismiss_commands`, and `adoption_evidence` (`touched_lines_changed`, `hunk_excerpt`)
- `out_path`: target `classified.json` path

## Classification Rules

Assign each finding exactly one `outcome` using this precedence order:

1. **`DISPUTED_FALSE_POSITIVE`**: A human reply or `dismiss_commands` reason explains a factual error in the finding (e.g., already guarded upstream, unreachable path, misread symbol or API contract).
2. **`DISMISSED_EXPLICIT`**: A `dismiss_commands` entry, `thumbs_down > 0`, or explicit rejection reply ("by design", "won't fix", "not needed", "intentional") rejects the suggestion without claiming factual error.
3. **`ADOPTED`**: Either `thumbs_up > 0` / positive confirmation reply, OR `adoption_evidence.touched_lines_changed` is `true` and `adoption_evidence.hunk_excerpt` addresses the defect described in `comment_body`.
   - When `diff_fallback` is `true` (e.g., force-push/rebase or overwritten round commit), verify that `hunk_excerpt` actually implements the suggested fix before choosing `ADOPTED` — do not treat arbitrary edits to nearby lines as adoption.
4. **`IGNORED_IMPLICIT`**: No positive adoption evidence and no explicit dismissal/dispute (PR merged without addressing the flagged lines).

## Field Normalization Rules

- Preserve `pr_id`, `finding_id`, `fp`, and `severity` **verbatim** from the harvested item:
  - `pr_id` + `finding_id` form the idempotency key (`pr_id:finding_id`) inside `memory-update`.
  - Never downgrade `P0` to `P1`/`P2` — `memory-update` relies on `severity == "P0"` to enforce the P0 never-suppress guard and populate `false_positive_calibration`.
- `category`: lowercase hyphenated category from the harvest (e.g., `"null-safety"`, `"style"`, `"security"`).
- `path_glob`: generalize `file` to the narrowest meaningful POSIX glob when multiple files share the pattern (e.g., `"src/auth/*.py"` or exact `"src/app.py"` when file-specific). Avoid overly broad `"**"`.
- `pattern_slug`: short lowercase hyphenated identifier naming the reusable defect/noise pattern (e.g., `"unchecked-none-return"`, `"avoid-strip-on-token"`). Use identical `(category, path_glob, pattern_slug)` tuples for findings representing the same pattern across PRs so counters aggregate correctly.
- `summary`: concise one-line description of the pattern.
- `thumbs_up` / `thumbs_down`: non-negative integers copied from the harvest.
- `human_rationale`: concise excerpt of the human reply or `dismiss_commands` reason (or `""` if none). For `P0` `DISPUTED_FALSE_POSITIVE`, capture the specific upstream guard cited so Pass 2 calibration is actionable.

## Required Output Schema

Write valid JSON to `out_path` matching `{"pr_count": <int>, "records": [...]}` (copy `pr_count` verbatim from the harvest so zero-finding merged PRs stay counted in daily metrics):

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
      "path_glob": "src/app.py",
      "pattern_slug": "unchecked-none-return",
      "summary": "Unchecked None return from refresh_token",
      "outcome": "ADOPTED",
      "thumbs_up": 1,
      "thumbs_down": 0,
      "human_rationale": "Fixed with explicit None guard"
    },
    {
      "pr_id": "42",
      "finding_id": "F-002",
      "fp": "b2c3d4e5f601",
      "severity": "P2",
      "category": "style",
      "path_glob": "src/*.py",
      "pattern_slug": "avoid-strip-on-token",
      "summary": "Avoid strip on opaque token",
      "outcome": "DISMISSED_EXPLICIT",
      "thumbs_up": 0,
      "thumbs_down": 1,
      "human_rationale": "intentional token normalization"
    },
    {
      "pr_id": "41",
      "finding_id": "F-003",
      "fp": "c3d4e5f60102",
      "severity": "P0",
      "category": "security",
      "path_glob": "src/auth/*.py",
      "pattern_slug": "missing-tenant-check",
      "summary": "Missing tenant ID validation on internal handler",
      "outcome": "DISPUTED_FALSE_POSITIVE",
      "thumbs_up": 0,
      "thumbs_down": 0,
      "human_rationale": "API gateway middleware enforces tenant scoping before routing"
    },
    {
      "pr_id": "40",
      "finding_id": "F-004",
      "fp": "d4e5f6010203",
      "severity": "P2",
      "category": "performance",
      "path_glob": "src/jobs/*.py",
      "pattern_slug": "repeated-config-load",
      "summary": "Reloads static config inside loop",
      "outcome": "IGNORED_IMPLICIT",
      "thumbs_up": 0,
      "thumbs_down": 0,
      "human_rationale": ""
    }
  ]
}
```

## Completion Reply

After writing `out_path`, reply with ONLY: `out_path`, `pr_count`, total records, and counts per `outcome`.
