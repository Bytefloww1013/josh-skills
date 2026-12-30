# Merge gate

Use when: Watching, fixing or merging a PR or a stack, or settling its review findings.

This is the one contract for the merge gate: its exit codes, what to do with each finding, and how to merge. When a step names this file, resolve it with `byte-stack assets resolve workflows merge-gate.md`.

## Run the gate

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>] [--scan <run dir>] [--project <session project dir>] [--method merge|rebase]
```

- Pass `--manifest` when the run recorded one.
- Pass `--project` when you work from another worktree.
- Pass `--method merge` or `--method rebase` only for a repository that doesn't squash.
- Always run this bundled command, not a copy of it.

Run it right before every merge call, after every review fix and wait. Also run it when a watched PR finishes its checks. After a push, wait for the checks and run it again. Its exit code decides on every host.

The gate runs the review check and the drift check, then reads the PR again. It never merges. Read every review and comment it prints. Fix or answer each finding in them, also on exit 0.

Save the output outside the run dir, for example in `<run dir>-gates`. It can hold a versioned plugin cache path, which the next drift scan would report.

## Settle each finding

Record one outcome for every finding, in each review and comment:

- `fixed`, with the commit.
- `answered`, with evidence that no change is needed.
- `moved`, with a link to the filed issue. A moved finding stays unfixed in this PR, so it is an escalation stop unless the user already approved the deferral.

**Escalation stop.** Stop and ask the user when a fix pass does any of these:

- abandons a fix, or leaves a finding unfixed
- defers a finding without the user's approval
- accepts a behavioral regression
- turns a finding into a documented limit or a test expectation
- narrows a contract

Approval to merge a PR or a queue does not cover these decisions. Leave the PR open, or open it if authorized, and record the pending decision as a merge blocker.

**Fresh review.** When a fix pass changes runtime behavior, or changes test expectations to accept a limit, get an independent review of the new head. Use a reviewer session separate from the implementor and from earlier reviews, and record its verdict. Continue on `PASS`. Continue on `PASS_WITH_CHANGES` only when every finding clears this section again. On `BLOCKING` or `NEEDS_INVESTIGATION`, stop and report.

Use `leaving-pr-comments` for replies. Write each post with `technical-writing`, then run `unslop`. Save it with its `<file>.claims` per `references/claims.md`, and send each `JUDGEMENT` claim to a claims refuter. Post only after `byte-stack check-claims` passes.

## Exit 0: confirm, then merge

1. Confirm each point the gate lists. These are the user's approval, a recorded outcome for every finding, and that every check you expect has started. The gate may add an approving review that GitHub still asks for, or a branch rule that it can't name.
2. Check that the head it prints is the head that was reviewed. If it is not, don't merge.
3. Merge only that head commit, with the repository's merge method (squash by default). Under T3, call `pull_request_merge` with `expectedHeadSha`. Otherwise run the merge command that the gate prints, which is pinned to the head.
4. Confirm the resulting commit on the target branch.

A release or deployment has its own approval and runbook.

## Exit 1: clear the blockers

Don't merge. Read the blockers under `== Merge gate` and do the steps the gate prints:

| Blocker | What to do |
| --- | --- |
| Plugin drift, a changed watched file or a pinned path | Follow `workflows/manifest-drift.md`. |
| The head moved, or the PR is merged or closed | Stop and report. |
| The PR is a draft | Stop and ask the user whether it is ready. |
| `checks still running` | Wait for the checks. |
| A merge conflict, or a branch behind its base | Update the branch, resolve any conflict, push, and wait for the checks. |
| A change request, an unresolved thread or a failed check | Fix or answer each finding, resolve its thread, push, and wait for the checks. A reviewer who requested changes must review again. |
| GitHub has not worked out whether the PR merges cleanly | Wait a few seconds. |

After each row that doesn't stop, apply [Settle each finding](#settle-each-finding) and run the gate again.

## Exit 2: unknown

Don't merge. Stop and report the cause that the message names, such as a missing sign-in, a rate limit, an unreadable scan folder, a broken repository check, or more than 50 comments since the head commit.

## Watch and fix a PR

1. Identify the PR, its current head and its required checks. Use the host's watch facility when it has one.
2. Read the logs of a failed check and reproduce the failure. Fix what you are authorized to fix, then verify the new head.
3. When the checks finish, run the gate and report its result with its output.
4. Merge only with explicit authorization.

## Land a stack

1. Identify the dependencies and use the repository's supported PR topology. Record each layer's base and head.
2. When a base changes, recheck every layer that depends on it.
3. Merge in dependency order. Run the gate on each layer's PR right before you merge that layer, and merge only on exit 0.

To hand back a stack without merging it, run the gate on each layer's PR and settle what the review check lists. For the handback only, report what the drift check lists, or that it could not run, without stopping. Hand back the reviewed heads, the check results, any drift, each layer's gate output and the merge order.
