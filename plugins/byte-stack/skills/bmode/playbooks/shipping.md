---
optional-companions: leaving-pr-comments
---

# Shipping

Use when: Land an approved change or a stack of PRs, or monitor a PR until its required checks and review finish.

Resolve and follow `workflows/merge-gate.md`. It holds the gate's exit codes, what to do with each finding, and the pinned merge.

1. Identify the PR, target branch, current head, outstanding review, required checks and merge authorization.
2. To watch a PR, follow the workflow's "Watch and fix a PR" section. Without merge authorization, report the gate's result and stop there.
3. For several dependent PRs, follow its "Land a stack" section. At run start, record a manifest as `workflows/manifest-drift.md` says, and pass it to every gate.
4. Right before each merge call, after every review fix and wait, run `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>] [--project <session project dir>]`. Merge only on exit 0, and only the head commit it prints.
5. Confirm the resulting commit on the target branch. A release or deployment has its own approval and runbook.
