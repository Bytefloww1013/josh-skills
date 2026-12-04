# Autopilot stack

Use when: Prepare a series of reviewed changes for handoff before merge.

Identify dependencies and use the repository’s supported PR topology. Record each layer’s base and head. Recheck dependents when a base changes. Before handing back, run `scripts/pr_review_status.py` on each layer's PR and address what it lists. Hand back the reviewed heads, check results, each layer's review status output and the merge order.
