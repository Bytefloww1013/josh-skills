---
principles: principle-prove-it-works
---

# Shipping

Use when: Land an approved change.

Verify merge authorization, target branch, head, outstanding review and required checks. Right before the merge call, after every review fix and wait, run the merge gate: `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>] [--project <session project dir>]`. Read every review and comment it prints. Fix or answer each finding in them, also on exit 0. After a push, wait for the checks and run the gate again. On exit 1, do the steps it prints. On exit 2, stop and report. On exit 0, merge with the repository merge method, pinned to the head commit it prints where the host allows it. For a repository that doesn't squash, pass `--method merge` or `--method rebase` to the gate. Confirm the resulting commit on the target branch. A release or deployment has its own approval and runbook.
