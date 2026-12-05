# Autopilot stack

Use when: Prepare a series of reviewed changes for handoff before merge.

Identify dependencies and use the repository’s supported PR topology. Record the loaded state at run start with `assets.py record --out <manifest> [--watch <rule file> ...]`, and record each layer’s base and head. Recheck dependents when a base changes. Before merging any layer, run `assets.py check --manifest <manifest>` (hard-stop to re-read changed files, apply any new gate and re-record on exit 1; stop and report on exit 2). Before handing back, run `scripts/pr_review_status.py` on each layer's PR and address what it lists, and run `assets.py check --manifest <manifest>`, reporting its result without stopping the handback. Hand back the reviewed heads, check results, any drift it reports, each layer's review status output and the merge order.
