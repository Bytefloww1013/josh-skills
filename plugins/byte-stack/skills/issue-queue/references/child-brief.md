# Issue child brief

The coordinator fills the inputs and gives this brief to one fresh child per issue. The child does one issue end to end and ends with one result line.

## Inputs

| Input | Value |
| --- | --- |
| Repo | `<owner/name>` |
| Clone | `<absolute path of the local clone>` |
| Issue | `#<N>` |
| Base SHA | `<SHA the branch starts from>` |
| Worktree | `<absolute path to create>`, or the worktree `delegate_task` made under T3 |
| PR | `<PR URL and head SHA>`, on a fix attempt only |
| Attempt | `<1 or 2>`, on a fix attempt only |
| Blockers | `<path of the blockers file>`, on a fix attempt only |

You may start one reviewer subagent for this issue. Start no other subagent. Don't merge the PR. Under T3, don't watch the PR, sleep or poll.

## Follow the repo's rules

Read the target repo's `AGENTS.md` or `CLAUDE.md` first. Its rules add to the steps here. The branch, commit and PR rules come from `docs/standards.md` in the home repo (`Bytefloww1013/home-repo`). Search with `rg`.

## Do the issue

1. Read the issue with `gh issue view <N> --repo <owner/name>`. If it has no acceptance criteria, or a blocker you can't resolve, end with the `BLOCKED` line.
2. Name the branch `<descriptor>/<action>-issue<N>-<two or three words>`, as `docs/standards.md` says. If the home repo has `scripts/names-check.ts`, check the branch name and the PR title with it.
3. Create the worktree at the given path on that branch, from the base SHA. Under T3, create the branch in the worktree `delegate_task` made.
4. Implement the issue with tests. Give each acceptance criterion a test or a check that you ran.
5. Run the repo's CI command until it passes. The repo's `AGENTS.md` or CI workflow names the command.
6. Review the diff with one reviewer subagent. Pick its model from `docs/agents/sub-agent-choice.md` in the home repo. The review is critical for an issue labelled `one-way-door` and non-critical for `two-way-door`. Fix or answer each finding. Record each outcome as `fixed`, `answered` or `open`.
7. Write the PR body with technical-writing, then run unslop on it. Start the body with `Closes #<N>`. Add a `Review findings` list with one line per finding and its outcome. Before you post, follow bmode's `references/claims.md`. Before you push to a public repo, run the home repo's `scripts/public_scan.py` on the diff and the body.
8. Commit with Conventional Commits and push the branch. Under T3, open the PR with `pull_request_create` when the branch is the thread's own. Otherwise, run `gh pr create --repo <owner/name> --head <branch>`, then pass the URL to `link_pull_request`.
9. Outside T3, wait for the checks with `gh pr checks <URL> --required --watch`. Under T3, return the check state as it is now. Don't fix red checks yourself. The coordinator starts a fix child.

## Do a fix attempt

On a fix attempt, skip steps 1 to 3. Under T3, check out the PR's branch in your worktree with `gh pr checkout <URL>`. Otherwise, work in the given worktree. Read the blockers file and fix or answer each blocker. Then do steps 5, 6 and 9 again. Update the PR body's `Review findings` list and push.

## Return one line

End with exactly one of these lines, and write nothing after it:

```text
PR <full URL>, head <SHA>, checks <passed|failed|pending>, findings <outcomes>
BLOCKED #<N>: <one-line reason>
```

`<SHA>` is the full head commit SHA of the PR. `<outcomes>` counts each outcome, such as `2 fixed, 1 answered, 0 open`. Write `none` when the review found nothing.
