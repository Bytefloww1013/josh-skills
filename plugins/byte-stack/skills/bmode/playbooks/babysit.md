---
skills: leaving-pr-comments
principles: principle-fix-root-causes, principle-prove-it-works
---

# Babysit

Use when: Monitor a PR through its required checks and review.

Identify the PR, current head and required checks. Use the host watch facility when available. Read failing logs, reproduce actionable failures, fix authorized issues and verify the new head. When the checks finish, and again right before any merge call, run the merge gate: `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>] [--project <session project dir>]`. Read every review and comment it prints. Fix or answer each finding in them, also on exit 0. After a push, wait for the checks and run the gate again. Use `leaving-pr-comments` for replies. On exit 1, do the steps it prints. On exit 2, stop and report. Report the final result of the gate with its output. Merge only with explicit authorization.
