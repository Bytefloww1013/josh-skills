---
principles: principle-sequence-verifiable-units, principle-prove-it-works
---

# Autopilot stack

Use when: Prepare a series of reviewed changes for handoff before merge.

Identify dependencies and use the repository’s supported PR topology. Record the loaded state at run start with `byte-stack assets record --out <manifest> [--watch <rule file> ...]` (from another worktree, add `--project <session project dir>` to `record` and the merge gate), and record each layer’s base and head. Recheck dependents when a base changes. Right before you merge any layer, run the merge gate: `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> --manifest <manifest>`. Read every review and comment it prints. Fix or answer each finding in them, also on exit 0. After a push, wait for the checks and run the gate again. Merge only on exit 0. On exit 1, do the steps it prints. On exit 2, stop and report. Before handing back, run the same command on each layer's PR and address what its review check lists. For the handback only, report what the drift check lists, or that it could not run, without stopping. Hand back the reviewed heads, check results, any drift it reports, each layer's merge gate output and the merge order.
