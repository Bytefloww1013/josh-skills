---
skills: leaving-pr-comments
principles: principle-fix-root-causes, principle-prove-it-works
---

# Babysit

Use when: Monitor a PR through its required checks and review.

Identify the PR, current head and required checks. Use the host watch facility when available. Read failing logs, reproduce actionable failures, fix authorized issues and verify the new head. When the checks finish, resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Use `leaving-pr-comments` for replies. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Right before any merge call, after every review fix and wait, run `assets.py check` (from another worktree, add `--project <session project dir>` to `record` and `check`) (on exit 1, hard-stop, fix any pinned path, re-read each changed or added file from the new root and any changed watched file, apply any new gate, re-record with `record --out <manifest> [--watch <file> ...]` (when `record` exits 1 with `superseded by:` or `check` reported `orphaned:`, switch to the new root it names for every later `record`, `resolve` and `check`) and report the version change, then repeat the review check and this check; on exit 2, stop and report). Report the final check and review state with its output. Merge only with explicit authorization.
