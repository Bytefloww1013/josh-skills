---
principles: principle-sequence-verifiable-units, principle-prove-it-works, principle-never-block-on-the-human
optional-companions: byte-handoff
---

# Autonomous run

Use when: Carry one authorized task through an observable exit condition.

Record the acceptance condition, branch and authorization limits, and run `assets.py record --out <manifest> [--watch <rule file> ...]` at the run root for long or multi-merge runs (from another worktree, add `--project <session project dir>` to `record` and `check`). Work in verifiable slices and rerun checks after each. Track changed assumptions and use a handoff if interrupted. When the exit condition includes a merge, follow the shipping playbook, including its review check (`scripts/pr_review_status.py`) and its final drift check (`assets.py check`) right before the merge call. Stop at completion or a concrete dependency requiring the user.
