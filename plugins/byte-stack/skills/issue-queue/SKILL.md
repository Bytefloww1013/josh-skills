---
name: issue-queue
description: "Work a queue of GitHub issues one at a time, each in a fresh child, and merge each PR only with approval. Use for /issue-queue."
disable-model-invocation: true
argument-hint: "<owner/repo> <N | issue numbers...>"
---

# Issue queue

Run a queue of issues in one repo. Each issue runs in its own fresh child, one after another. The coordinator, which is you, holds only the queue and one result line per issue. Don't read diffs, test output, or review text unless a stop rule asks for it. Send long command output to a file in the run dir and act on the exit code.

## Inputs

- The target repo as `owner/name`, and the path of its local clone.
- Either a number `N` of issues to pick, or an explicit list of issue numbers.
- The local path of the home repo (`Bytefloww1013/home-repo`), when present, for shared standards (`docs/standards.md`), model selection (`docs/agents/sub-agent-choice.md`), and optional helper scripts (`scripts/next_issues.py`, `scripts/names-check.ts`, `scripts/public_scan.py`). When no home repo is present, use the target repo's own rules and the host's default models.

Ask once for a missing input. Before reading or touching the target clone, check the session's `AGENTS.md` (and the home repo's `AGENTS.md`) for off-limits repo rules. If a rule puts the target repo off limits without the user's consent, stop and ask. Then read the target repo's `AGENTS.md` or `CLAUDE.md`, and follow its rules over the defaults here.

## Before the first child

1. Locate the installed `bmode` skill, which is the sibling `../bmode` in a full plugin install. If it is missing, report that `bmode` is required and stop.
2. Pick a run dir outside the target clone. Record the loaded plugin state with `sh "<bmode directory>/bin/launch.sh" byte-stack assets --cwd <clone> record --out <run dir>/manifest.json --project <session project dir> --watch <target AGENTS.md or CLAUDE.md> <home>/docs/standards.md` (pass only the rule files that exist). If `record` exits 1 with `superseded by:`, follow `bmode`'s `playbooks/autopilot-full.md` drift steps: re-read the changed files from the new root, then record again using the new root's own `byte-stack assets`.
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
#12: PR https://github.com/owner/name/pull/40, head 1a2b3c4, checks and reviews passed, findings 2 fixed, 1 answered, 0 open; merged
#15: running
```

## Run the loop

For each issue in the queue:

1. Run `sh "<bmode directory>/bin/launch.sh" byte-stack assets --cwd <clone> check --manifest <run dir>/manifest.json --project <session project dir>`. Follow `bmode`'s `playbooks/autopilot-full.md` drift steps: on exit 1, stop, re-read the changed files from the new root (when superseded or orphaned), then record and resolve again with the new root's own `byte-stack assets` before continuing. On exit 2, stop and report.
2. Fetch the target clone. Take the base SHA with `git rev-parse origin/<default branch>`.
3. Fill [references/child-brief.md](references/child-brief.md) with the repo, clone path, home repo path or `none`, `bmode` directory, issue, base SHA, and worktree. If you save the filled brief, save it outside the run dir, because it names the `bmode` directory and the drift check scans the run dir. Under T3, choose the worktree mode as [Under T3](#under-t3) says. Otherwise, give the path `<clone>-wt/issue<N>`.
4. Start one fresh child with the brief and wait for it to finish. Start no second child while one runs.
5. Read only the child's last line. It must match one of the two result forms in the brief.
6. If the line matches neither form, find the PR by its branch with `gh pr list --repo <owner/name> --state open --limit 200 --json url,headRefName,headRefOid --jq '.[] | select(.headRefName | test("-issue<N>-"))'`. If you find one PR, read its checks with `pull_request_read` or `gh pr checks`, then go on with its URL, head SHA, and check state. If you find none, stop the queue.
7. On `BLOCKED #N: <reason>`, stop the queue.
8. On `checks and reviews pending`, wait for the checks on that head SHA, then go on with the state they end in. On `checks and reviews failed`, start a fix child as [Fix a red PR](#fix-a-red-pr) says. On `checks and reviews passed`, apply the [merge gate](#apply-the-merge-gate).
9. Write the issue's result line to the ledger.
10. Sync the default branch in the target clone with `git fetch`, `git switch <default branch>`, and `git pull --ff-only`. Then go to the next issue.

If a PR is not merged, leave it open and record it in the ledger. Skip every later issue that depends on it.

## Apply the merge gate

Merge a PR only when all of these are true:

- The user approved merges for this queue.
- Every required check passes on the head SHA the child returned.
- The child returned the `PR` line with no `open` finding. The child checks `bmode`'s `playbooks/autopilot-full.md` steps 6 through 8 itself, as [references/child-brief.md](references/child-brief.md) says. It returns `BLOCKED` when an escalation stop applies or a fresh review doesn't pass. If you found the PR yourself in step 6 of the loop, nothing shows that those checks passed. Leave the PR open and ask the user.
- Right before the merge call, run from the target clone, `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> --manifest <run dir>/manifest.json --project <session project dir> > <gate dir>/pr<N>-gate.log` exits 0, and the head commit it prints is the one the child returned. `<gate dir>` is a folder outside the run dir, such as `<run dir>-gates`. Make it before the first gate. The drift check scans the run dir, and a saved gate there that names a plugin cache path blocks the next merge.

On exit 0, read the whole file, confirm the points it lists, and check the printed head. If it is not the head the child returned, don't merge. Stop the queue and report.

If the gate exits 1, read what blocks the merge under `== Merge gate` in that file. For plugin drift, a changed watched file or a pinned path, follow the recovery steps in the file, use the new root as `<bmode directory>` when the loaded one was replaced, and rerun the gate. If the head moved, or the PR is a draft, merged or closed, stop the queue and report. For anything else, go to [Fix a red PR](#fix-a-red-pr). If the gate exits 2, stop the queue and report.

Merge with squash and pin the merge to the head SHA. Under T3, call `pull_request_merge` with `repository`, `number`, `method: "squash"`, and `expectedHeadSha`. Otherwise, run the merge command that the gate prints.

## Fix a red PR

The coordinator owns the count of fix attempts, at most two per PR. A fix attempt is one fresh fix child. The child that opened the PR doesn't fix red checks itself.

If the merge gate exits 1 and `<gate dir>/pr<N>-gate.log` lists only `checks still running` as blocked, don't start a fix child. Wait as step 8 says and rerun the gate. If GitHub `has not worked out yet` whether the PR merges cleanly, wait a few seconds and rerun the gate first.

Start a fix child only for failed checks, a merge conflict, a change request, or unresolved review threads. Give it the same brief plus the PR URL, the head SHA, the attempt number, and the path of the blockers file. If the merge gate blocked the PR, the blockers file is `<gate dir>/pr<N>-gate.log`. If a check failed before the gate ran on this head, write the failed check names, one per line, to `<gate dir>/pr<N>-blockers.txt` and give that path. After the fix child ends, go back to step 5 of the loop.

## Stop the queue

Stop the queue, keep the ledger, and report to the user in each of these cases:

- A child returns `BLOCKED`, for example when its issue has no acceptance criteria.
- A blocker stays unresolved, such as a failed drift check or a review finding that a fix child could not fix or answer.
- A PR is still red after two fix attempts. Report the raw CI logs of the failed checks. Under T3, get them from `ci_logs`. Otherwise, run `gh run view <run id> --log-failed`.

A stopped queue starts no further child. Report the ledger, the stop reason, and each open PR.

## Under T3

You are running under T3 (T3 Code) when `orchestrator_capabilities` and `delegate_task` are available in your tool list. Otherwise, use the non-T3 path below.

- Call `orchestrator_capabilities` once before the first child.
- Check `t3_project_list` for the target clone. If it is missing and `t3_project_create` is available, register the target clone first. Then start each child with `delegate_task`, `target.projectId` set to that project, and `isolation: "worktree"`. In the brief, tell the child to switch to the issue branch from `<base SHA>`, and on a fix attempt to check out the PR detached (`gh pr checkout <URL> --detach`) and push with `git push origin HEAD:<head branch>`.
- If the target clone can't be registered as a T3 project, create a detached worktree with `git -C <clone> worktree add --detach <clone>-wt/issue<N> <base SHA>` and run `delegate_task` with `isolation: "shared"` scoped to that path. The child reads the issue, names the branch, and creates it there. That exception overrides T3's same-repo worktree rule when targeting an external repo.
- Pick the child's model from the home repo's `docs/agents/sub-agent-choice.md`. A child is an implementor. Follow `sub-agent-choice.md`'s critical rule: a job is critical when it is important or its issue is labelled `one-way-door`, and non-critical otherwise.
- Follow the child's `next`. Don't poll a child with `task_status`, sleep, watchers, or scheduled wakeups.
- A T3 child doesn't watch PRs, so it may return `checks and reviews pending`. Call `watch_pull_request` on the PR and end the turn. When it wakes you, read the checks with `pull_request_read`.
- Link each PR with `link_pull_request`. Before you report, call `unwatch_pull_request` on each PR you watched.

Outside T3, start each child with the host's own subagent tool, in the foreground, with a fresh context.
