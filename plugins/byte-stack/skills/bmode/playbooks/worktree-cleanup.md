# Worktree cleanup

Use when: Clean up completed worktrees.

Inventory worktrees and their branches. Verify the intended change landed, including squash merges. Check for untracked files, dirty changes, unpublished commits and active work. Before removal, resolve and run `scripts/run_dir_usage.py` on the directory that holds the run folders (`python3 "<script path>" <runs root>`) and report the run folders and build dirs it lists. Obtain authorization before any removal or deletion. Remove build output first, then archive or remove the reports and logs beside it. Verify the remaining inventory and rerun the check.
