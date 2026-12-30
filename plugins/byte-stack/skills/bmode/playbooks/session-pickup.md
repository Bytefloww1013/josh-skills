---
skills: takeover
---

# Session pickup

Use when: Pick up unfinished work from a previous session or its handoff notes, and resume it. Not for pausing or writing a handoff (use byte-handoff).

To finish another author's PR, use `takeover`.

Read the handoff and original goal. Compare its branch, commit, working changes and completed checks to the actual checkout. If it names a run manifest, run `byte-stack assets check --manifest <path>`. Otherwise compare any recorded plugin version with `byte-stack assets check`. Recover from plugin drift as `workflows/manifest-drift.md` says, and resolve any checkout drift, before you resume the first unfinished step.
