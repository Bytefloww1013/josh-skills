# Shipping

Use when: Land an approved change.

Verify merge authorization, target branch, head, outstanding review and required checks. Before the merge, run `assets.py check` (with `--manifest <manifest>` when the run recorded one): on exit 1, hard-stop, fix any pinned path, re-read each changed file from the new root, apply any new gate, record the new state and report the version change; on exit 2, stop and report. Then resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Merge with the repository merge method, pinned to that head where the host allows it. Confirm the resulting commit on the target branch. A release or deployment has its own approval and runbook.
