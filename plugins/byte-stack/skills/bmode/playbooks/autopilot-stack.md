---
principles: principle-sequence-verifiable-units, principle-prove-it-works
---

# Autopilot stack

Use when: Prepare a series of reviewed changes for handoff before merge.

Identify dependencies and use the repository’s supported PR topology. Record the loaded state at run start with `assets.py record --out <manifest> [--watch <rule file> ...]` (from another worktree, add `--project <session project dir>` to `record` and `check`), and record each layer’s base and head. Recheck dependents when a base changes. Before merging any layer, run its review check (`scripts/pr_review_status.py`) until it exits 0, then, right before the merge call, run `assets.py check --manifest <manifest>` (on exit 1, hard-stop, fix any pinned path, re-read each changed or added file from the new root and any changed watched file, apply any new gate, re-record with `record --out <manifest> [--watch <file> ...]` (when `record` exits 1 with `superseded by:` or `check` reported `orphaned:`, switch to the new root it names for every later `record`, `resolve` and `check`) and report the version change, then repeat both; on exit 2, stop and report). Before handing back, run `scripts/pr_review_status.py` on each layer's PR and address what it lists, and run `assets.py check --manifest <manifest>`, reporting its result without stopping the handback. Hand back the reviewed heads, check results, any drift it reports, each layer's review status output and the merge order.
