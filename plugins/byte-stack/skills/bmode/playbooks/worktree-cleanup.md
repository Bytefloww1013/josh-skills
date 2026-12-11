---
principles: principle-prove-it-works
---

# Worktree cleanup

Use when: Clean up completed worktrees.

Inventory worktrees and their branches. Verify the intended change landed, including squash merges. Check for untracked files, dirty changes, unpublished commits and active work. Before removal, resolve and run `scripts/run_dir_usage.py` on the directory that holds the run folders (`python3 "<script path>" <runs root>`) and report the run folders and build dirs it lists. Exit 1 is a complete inventory with a run folder over the limit: continue to the authorization and build-removal steps below. Exit 2 means the measurement failed: fix the cause and rerun until the check exits 0 or 1 before removing anything. Obtain authorization before any removal or deletion. Remove the authorized build output first, then archive the reports and logs beside it; never remove them. Verify the remaining inventory and rerun the check.
