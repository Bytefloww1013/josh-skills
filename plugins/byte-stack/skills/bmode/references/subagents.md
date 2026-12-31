# Delegating a bounded task

Use the host's native delegation mechanism when available and authorized. Respect the user's model choice and repository policy. Otherwise inherit a supported default. Give each writer a separate checkout and pass its absolute worktree, accepted spec, base revision, file ownership and exit checks. A child follows the playbook inlined in its brief and resolves other assets from its assigned checkout.

Use the host's cancel command on any superseded, stopped or rate-limited delegate. Confirm the delegate has stopped before you reuse its worktree, or give the replacement a new checkout.

For structured briefs run `byte-stack fill-brief --keys ROLE` from the target worktree, then `byte-stack fill-brief ROLE --values inputs.json --out brief.md`. Pass the resulting brief to the delegate. Run `byte-stack check-report ROLE report.md` from the same worktree. Each command resolves the same repo-local brief override. Verify the evidence and checks yourself before accepting the result.

Each round boundary is a gate. Before a new delegate round, run `byte-stack run-dir-usage <parent of RUN_DIR>` on the directory that holds the run folders. Exit 1 names each run folder over the limit (`--max-gb`, default 1) and its heaviest build dirs. Exit 2 means the measurement failed (bad input, a symlinked root, or a directory or file it could not read) and also blocks the round. After exit 1, move that build output out of the run folder. Delete it only with the user's authorization. After exit 2, fix the cause. Start no further round until the check exits 0.
