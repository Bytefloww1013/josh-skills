---
skills: takeover
principles: principle-prove-it-works
optional-companions: byte-handoff
---

# Session pickup

Use when: Resume unfinished work from a previous session or handoff. Not for ending an active session (use pause-safely).

To finish another author's PR, use `takeover`.

Read the handoff and original goal. Compare its branch, commit, working changes and completed checks to the actual checkout. If it names a run manifest, run `byte-stack assets check --manifest <path>` (from another worktree, add `--project <session project dir>` to `record` and `check`); otherwise compare any recorded plugin version with `byte-stack assets check`. Resolve any checkout or plugin drift and re-read changed files before resuming the first unfinished step.
