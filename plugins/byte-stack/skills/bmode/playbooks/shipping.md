---
principles: principle-prove-it-works
---

# Shipping

Use when: Land an approved change.

Verify merge authorization, target branch, head, outstanding review and required checks. Resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Right before the merge call, after every review fix and wait, run `assets.py check` (with `--manifest <manifest>` when the run recorded one, and `--project <session project dir>` from another worktree, also on `record`): on exit 1, hard-stop, fix any pinned path, re-read each changed or added file from the new root and any changed watched file, apply any new gate, re-record with `record --out <manifest> [--watch <file> ...]` (when `record` exits 1 with `superseded by:` or `check` reported `orphaned:`, switch to the new root it names for every later `record`, `resolve` and `check`) and report the version change, then repeat the review check and this check; on exit 2, stop and report. Merge with the repository merge method, pinned to that head where the host allows it. Confirm the resulting commit on the target branch. A release or deployment has its own approval and runbook.
