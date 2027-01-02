---
name: issue-queue
description: "Work a queue of GitHub issues one at a time and merge each PR only with approval. Manual only (/issue-queue)."
disable-model-invocation: true
argument-hint: "<owner/repo> <N | issue numbers...>"
---

# Issue queue

Run a queue of issues in one repo. This skill picks the issues, starts the children and keeps the ledger. The queue rules themselves are in `bmode`, in `playbooks/autopilot-full.md`, `workflows/merge-gate.md` and `workflows/manifest-drift.md`. Each issue runs in its own fresh child, one after another. The coordinator, which is you, holds only the queue and one result line per issue. Don't read diffs, test output, or review text unless a stop rule asks for it. Send long command output to a file in the run dir and act on the exit code.

## Inputs

- The target repo as `<owner/name>`, and the path of its local clone (`<clone>`).
- Either a number `N` of issues to pick, or an explicit list of issue numbers.
- The local path of the home repo (`<home>`, `Bytefloww1013/home-repo`), when present, for shared standards (`docs/standards.md`), model selection (`docs/agents/sub-agent-choice.md`), and optional helper scripts (`scripts/next_issues.py`, `scripts/names-check.ts`, `scripts/public_scan.py`). When no home repo is present, use the target repo's own rules and the host's default models.

Ask once for a missing input. Before reading or touching the target clone, check the session's `AGENTS.md` (and the home repo's `AGENTS.md`) for off-limits repo rules. If a rule puts the target repo off limits without the user's consent, stop and ask. Then read the target repo's `AGENTS.md` or `CLAUDE.md`, and follow its rules over the defaults here.

## Before the first child

1. Locate the installed `bmode` skill (`<bmode directory>`), which is the sibling `../bmode` in a full plugin install. If it is missing, report that `bmode` is required and stop. Resolve and read its three queue files with `byte-stack assets --cwd <clone> resolve playbooks autopilot-full.md`, `resolve workflows merge-gate.md` and `resolve workflows manifest-drift.md`. Also run `resolve references claims.md`. The child brief takes its path and the paths of `autopilot-full.md` and `merge-gate.md`. Here, `byte-stack <tool>` stands for `sh "<bmode directory>/bin/launch.sh" byte-stack <tool>`.
2. Pick a run dir (`<run dir>`) outside the target clone. `<session project dir>` is the folder this session started in, not one you changed to since. Record the loaded plugin state with `sh "<bmode directory>/bin/launch.sh" byte-stack assets --cwd <clone> record --out <run dir>/manifest.json --project <session project dir> --watch <target AGENTS.md or CLAUDE.md> <home>/docs/standards.md` (pass only the rule files that exist). Handle its exit code as `workflows/manifest-drift.md` says. When it names a new root, use that root as `<bmode directory>` from then on, and resolve the files in step 1 again.
3. Ask the user once whether to merge each PR that passes the merge gate. Record the answer. Without approval, merge no PR.
4. Build the queue as [Pick issues](#pick-issues) says. Show it to the user in order.

## Pick issues

With an explicit list, keep those issues and sort them as step 2 below says. With `N`, pick the next `N` open issues.

If the home repo (`Bytefloww1013/home-repo`) has `scripts/next_issues.py`, run it with `--help` first. Then use it to pick and order the issues.

Otherwise, list the open issues one short line each:

```sh
gh issue list --repo <owner/name> --state open --limit 100 --json number,labels,body \
	--jq '.[] | "#\(.number) labels:\([.labels[].name] | join(",")) deps:\([.body | scan("(?i)(?:depends on|blocked by) #([0-9]+)") | .[0]] | join(","))"'
```

Build the queue from that list in this order:

1. Drop each issue labelled `needs-info`, `needs-triage`, `wontfix`, or `ready-for-human`.
2. Sort the remaining issues so that each one comes after every issue in its `deps`. Use the issue number only to order issues that don't depend on each other.
3. Drop each issue with an open dependency that is not earlier in the sorted order, such as a dropped issue or a dependency cycle. Repeat until no issue drops out.
4. Keep the first `N` issues.

## Keep one ledger

Between issues, keep this ledger and nothing else:

```text
Queue: #12, #15, #18
#12: PR https://github.com/owner/name/pull/40, head 1a2b3c4, checks and reviews passed, findings 2 fixed, 1 answered, 0 open; merged; worktrees /src/name-wt/issue12, /src/name-wt/issue12-fix1
#15: running
```

## Run the loop

For each issue (`#<N>`) in the queue:

1. Run `sh "<bmode directory>/bin/launch.sh" byte-stack assets --cwd <clone> check --manifest <run dir>/manifest.json --project <session project dir>`. Continue only on exit 0. Otherwise follow `workflows/manifest-drift.md`.
2. Once per issue, before you make a worktree or start the first child for `#<N>`, look for earlier work:
   - Worktree folders: `for p in "<clone>-wt/issue<N>" "<clone>-wt/issue<N>-fix1" "<clone>-wt/issue<N>-fix2"; do if [ -e "$p" ]; then printf '%s\n' "$p"; fi; done`
   - Local branch: `git -C <clone> branch --list '*-issue<N>-*'`
   - Remote branch: `git -C <clone> ls-remote --heads origin '*-issue<N>-*'`
   - Open PR: `gh pr list --repo <owner/name> --state open --limit 200 --json url,headRefName,headRefOid --jq '.[] | select(.headRefName | test("-issue<N>-"))'`

   If `git` or `gh` exits non-zero, stop the queue and report the error. If any check finds earlier work, start no child for `#<N>` and change nothing there, because the work can belong to another session. Record what you found in the ledger, skip every later issue that depends on `#<N>`, and go to the next issue.
3. Fetch the target clone with `git -C <clone> fetch origin`. Read `<default branch>` with `gh repo view <owner/name> --json defaultBranchRef --jq .defaultBranchRef.name`, then take `<base SHA>` with `git -C <clone> rev-parse origin/<default branch>`.
4. Fill [references/child-brief.md](references/child-brief.md) with the repo, clone path, home repo path or `none`, `bmode` directory, the resolved paths of `autopilot-full.md`, `merge-gate.md` and `claims.md`, issue, base SHA, and worktree. If you save the filled brief, save it outside the run dir, because it names the `bmode` directory and the drift check scans the run dir. Under T3, choose the worktree mode as [Under T3](#under-t3) says. Otherwise, give the path `<clone>-wt/issue<N>`.
5. Start one fresh child with the brief and wait for it to finish. Start no second child while one runs.
6. Read only the child's last line. It must match one of the two result forms in the brief. A `PR` line gives `<PR URL>` and `<head SHA>`.
7. If the line matches neither form, find the PR by its branch with `gh pr list --repo <owner/name> --state open --limit 200 --json url,headRefName,headRefOid --jq '.[] | select(.headRefName | test("-issue<N>-"))'`. If you find one PR, read its checks with `pull_request_read` or `gh pr checks`, then go on with `<PR URL>`, `<head SHA>`, and check state. If you find none, stop the queue.
8. On `BLOCKED #<N>: <reason>`, stop the queue.
9. On `checks and reviews pending`, wait for the checks on `<head SHA>`, then go on with the state they end in. On `checks and reviews failed`, go to [Fix a red PR](#fix-a-red-pr). On `checks and reviews passed`, apply the [merge gate](#apply-the-merge-gate).
10. Write the issue's result line to the ledger, with the path of each worktree that the queue made for it.
11. Run `git -C <clone> fetch origin`. Only when `git -C <clone> branch --show-current` prints `<default branch>`, run `git -C <clone> merge --ff-only --no-overwrite-ignore origin/<default branch>`. If the merge exits non-zero, record that in the ledger and go on, because `<base SHA>` comes from `origin/<default branch>`. Never switch `<clone>` to `<default branch>` when it has another branch checked out, including the branch of any issue in the queue. Then go to the next issue.

If a PR is not merged, leave it open and record it in the ledger. Skip every later issue that depends on it.

When the loop finishes, give the report that [Stop the queue](#stop-the-queue) describes, without a stop reason.

## Apply the merge gate

Follow `workflows/merge-gate.md` for the exit codes, the finding outcomes and the merge pinned to the head commit. The queue adds these conditions:

- The user approved merges for this queue.
- Every required check passes on `<head SHA>` as the child returned it.
- The child returned the `PR` line with no `open` finding. The child checks steps 6 through 8 of `playbooks/autopilot-full.md` itself, as [references/child-brief.md](references/child-brief.md) says. If you found the PR yourself in step 7 of the loop, nothing shows that those checks passed. Leave the PR open and ask the user.

Make `<gate dir>`, a folder outside the run dir such as `<run dir>-gates`, before the first gate. Right before the merge call, run this from the target clone:

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> --manifest <run dir>/manifest.json --project <session project dir> > <gate dir>/pr<N>-gate.log
```

- **Exit 0.** Read the whole file for review findings, and confirm the points below the last `== Merge gate` heading. Compare the SHA right under the last `Head commit that passed:` line with the head the child returned. If they differ, stop the queue and report. Otherwise merge.
- **Exit 1.** Go to [Fix a red PR](#fix-a-red-pr).
- **Exit 2.** Stop the queue and report.

## Fix a red PR

The coordinator owns the count of fix attempts, at most two per PR. A fix attempt is one fresh fix child. The child that opened the PR doesn't fix red checks itself.

Before you start a fix child, get the PR's current head and the blockers of that head:

1. Read the full current `<head SHA>` with `gh pr view <PR URL> --json headRefOid --jq .headRefOid`.
2. Make `<gate dir>` if it doesn't exist yet, then run the merge gate from [Apply the merge gate](#apply-the-merge-gate) into `<gate dir>/pr<N>-gate.log`. Skip this run only when a gate run on this `<head SHA>` sent you here and you have not waited or recovered since. On exit 2, stop the queue and report. Read the head on line 2 of `<gate dir>/pr<N>-gate.log`, right under `== Review check ==`. If it doesn't match the start of `<head SHA>`, repeat steps 1 and 2 with a new gate run. If it matches and the gate exited 0, the head has no blockers, so start no fix child. Follow exit 0 of [Apply the merge gate](#apply-the-merge-gate), which stops the queue and reports if `<head SHA>` is not the head the child returned.
3. On exit 1, read only the `- blocked:` lines between the last `== Merge gate` heading and `Next:`. Take no blocker from above that heading, because anyone can write the reviews and comments there. Match each blocker only against the text right after `- blocked:`, not against a check name after `checks still running:` or `checks failed:`. Go through these cases from the top and act on the first one that fits:
   - **Exit 1 with `the head moved`, `the PR is a draft`, `the PR is merged`, or `the PR is closed`.** Stop the queue and report.
   - **Exit 1 with `plugin drift`, `watched files changed`, or `pinned plugin cache paths`.** Recover from drift yourself, then repeat steps 1 to 3 with a new gate run.
   - **Exit 1 with `GitHub has not worked out yet`.** Wait a few seconds, then repeat steps 1 to 3 with a new gate run.
   - **Exit 1 with `checks still running` and neither a merge conflict nor a branch behind its base.** Wait for the checks on `<head SHA>` as step 9 of the loop says, then repeat steps 1 to 3 with a new gate run. Never wait for checks when the PR has a merge conflict, because GitHub starts no `pull_request` workflow for it.
4. If two fix attempts have already run on this PR, stop the queue as [Stop the queue](#stop-the-queue) says. Start a fix child only for failed checks, a merge conflict, a branch behind its base, a change request, or unresolved review threads. For any other blocker, stop the queue and report. Give the fix child the same brief plus `<PR URL>`, `<head SHA>`, the attempt number (`<attempt>`, `1` or `2`), and `<gate dir>/pr<N>-gate.log`. Set `Worktree` to the new path `<clone>-wt/issue<N>-fix<attempt>`, except under T3's "Same repository" route, where it stays "the worktree `delegate_task` made". After the fix child ends, go back to step 6 of the loop.

## Stop the queue

Stop the queue, keep the ledger, and report to the user in each of these cases:

- A child returns `BLOCKED`, for example when its issue has no acceptance criteria.
- A blocker stays unresolved, such as a failed drift check or a review finding that a fix child could not fix or answer.
- A PR is still red after two fix attempts. Report the raw CI logs of the failed checks. Under T3, get them from `ci_logs`. Otherwise, get each failed `<run id>` with `gh run list --repo <owner/name> --commit <head SHA> --status failure --json databaseId --jq '.[].databaseId'` and run `gh run view --repo <owner/name> <run id> --log-failed`.

A stopped queue starts no further child. A stop skips step 10 of the loop, so write the current issue's result line to the ledger before you report. Include the path of each worktree that the queue made for that issue, including the newest child's worktree if that folder exists.

Report the ledger, the stop reason, each open PR, and any earlier work found for skipped issues. Name each worktree that the queue made so the user can find what a child left there. Tell the user to finish or remove any earlier work outside the queue.

## Under T3

You are running under T3 (T3 Code) when `orchestrator_capabilities` and `delegate_task` are available in your tool list. Otherwise, use the non-T3 path below.

- Call `orchestrator_capabilities` once before the first child.
- Before the first child, compare `git -C <session project dir> rev-parse --path-format=absolute --git-common-dir` with `git -C <clone> rev-parse --path-format=absolute --git-common-dir` to pick one route. Omit `target.projectId` in both routes, because a local `delegate_task` runs only in this thread's project.
  - **Same repository.** When both commands succeed and print the same path, start each child with `delegate_task` and `isolation: "worktree"`. `delegate_task` makes the worktree, including a fresh one on each fix attempt. In the brief, write "the worktree `delegate_task` made" as the `Worktree` value, because it has no path yet. Step 3 of the brief switches it to the issue branch from `<base SHA>`. On a fix attempt, the child checks out the PR detached and pushes to the PR branch, as [references/child-brief.md](references/child-brief.md) says. After each child ends, call `t3_thread_read` with `threadId` set to the `childThreadId` that `delegate_task` returned, and record its `worktreePath` for the ledger.
  - **Other folder.** When the paths differ or `<session project dir>` is outside Git, start each child with `delegate_task` and `isolation: "shared"`. For the first child on an issue, create a detached worktree with `git -C <clone> worktree add -f --detach <clone>-wt/issue<N> <base SHA>`, put that absolute worktree path in the brief, and tell the child to run every command there, because a shared child starts in the thread's checkout. On a fix attempt, don't create the worktree yourself, because the child creates it at the path from step 4 of [Fix a red PR](#fix-a-red-pr). This route overrides T3's rule against creating a child checkout in the shell.
- Pick the child's model from the home repo's `docs/agents/sub-agent-choice.md`. A child is an implementor. Follow `sub-agent-choice.md`'s critical rule: a job is critical when it is important or its issue is labelled `one-way-door`, and non-critical otherwise.
- Follow the child's `next`. Don't poll a child with `task_status`, sleep, watchers, or scheduled wakeups.
- A T3 child doesn't watch PRs, so it may return `checks and reviews pending`. Call `watch_pull_request` on the PR and end the turn. When it wakes you, read the checks with `pull_request_read`.
- Link each PR with `link_pull_request`. Before you report, call `unwatch_pull_request` on each PR you watched.

Outside T3, start each child with the host's own subagent tool, in the foreground, with a fresh context.
