# Babysit

Use when: Monitor a PR through its required checks and review.

Identify the PR, current head and required checks. Use the host watch facility when available. Read failing logs, reproduce actionable failures, fix authorized issues and verify the new head. When the checks finish, run `assets.py check` before any merge (hard-stop to re-read changed files, apply any new gate and re-record on exit 1; stop and report on exit 2), then resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Report the final check and review state with its output. Merge only with explicit authorization.
