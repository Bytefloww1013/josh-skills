---
principles: principle-sequence-verifiable-units, principle-prove-it-works
---

# Autopilot stack

Use when: Prepare a series of reviewed changes for handoff before merge.

Identify dependencies and use the repository’s supported PR topology. Record the loaded state at run start with `assets.py record --out <manifest> [--watch <rule file> ...]` (from another worktree, add `--project <session project dir>` to `record` and the merge gate), and record each layer’s base and head. Recheck dependents when a base changes. Right before you merge any layer, run the merge gate: `python3 "<bmode directory>/scripts/merge_gate.py" <PR URL> --manifest <manifest>`. Read every review and comment it prints, and merge only on exit 0. On exit 1, do the steps it prints and run it again. On exit 2, stop and report. Before handing back, run the same command on each layer's PR and address what its review check lists. For the handback only, report plugin drift or a drift check that could not run without stopping. Hand back the reviewed heads, check results, any drift it reports, each layer's merge gate output and the merge order.
