---
name: file-pr
description: "Write and file a concise pull request. Use when the user asks to file, open, create, make, or draft a PR or pull request."
disable-model-invocation: false
---

# File PR

This skill works on its own: check the branch, write the title and body, and file
the PR. When bmode's `opening-a-pr` playbook runs it, the playbook handles
`review-loop`, repo checks and claims. On its own, run the repo's checks first.

Before filing, check whether a PR for this branch already exists. Review the
diff locally against the base branch (usually `origin/main`) to make sure its
contents match the goal.

PR titles usually become commit messages, so follow the repository's title
conventions. Look at recently merged PRs and Git history for examples. Prefer a
concise, human-readable title that explains why the change matters:

BAD

> ❌ perf(server): negotiate permessage-deflate on the websocket

GOOD

> ✅ perf(server): cut websocket frame size by 70%+ with gzipping

Open the description with a simple explanation of the problem based on the
user's original prompt, then briefly explain the solution. Do not lead with an
implementation inventory:

BAD

> ❌ Removed implicit workspace carry-over from every "new thread" entry point (cmd+n / cmd+shift+o, sidebar v1/v2 buttons, command palette). New threads inherit only the project from context; branch, worktree, and env mode always come from the configured defaults. Deleted buildContextualThreadOptions, startNewThreadInProjectFromContext, and the v1 sidebar's seed-context machinery.

GOOD

> ✅ My "new worktree" default was ignored when starting new threads on existing worktrees. Super unintuitive. Now your preferences always apply.

Include a brief Verification section stating how you proved the change (repro
command output, temporary test run before cleanup, scenario run, or
before/after captures). When no permanent test cleared the repo's bar, write
`Tests kept: none` and show the proof instead.

If the repo or harness sets a PR attribution line, use it instead of the footer
below. Otherwise end with the model name and harness that made the changes, for
example `Created with <model> in <harness>.` Include subagent models that wrote
part of the change. Use the human-readable model name reported by the harness,
runtime info, or model catalog rather than a raw slug. Treat models reported by
the harness as public by default; do not omit or replace a known model name
because it is newer than your training cutoff or unfamiliar. Use the harness
name alone only when the harness does not expose a model identity, and never
substitute another model's name.

Run `technical-writing`, then `unslop`, on the body. Keep it plain and lead
with the problem. Save it to `<file>` with `<file>.claims` covering the title
and body. Cover a version in the footer's model name with a `PROPOSED <token>`
line. The token is the version alone, such as `2.1` for `Example Model 2.1`. When
bmode is installed, its `byte-stack check-claims` prints each token that still
needs a line. Use `--body-file <file>` for
`gh pr create` or `gh pr edit`.

Before submission, check the title, description, quotes, and attachments for
secrets and private details.

Open a real PR rather than a draft so review bots run. If `gh pr create` fails
because the GraphQL rate limit is used up, first run bmode's
`sh "<bmode directory>/bin/launch.sh" byte-stack check-claims --title "<title>" <file>` by hand. If it passes, open it through REST with
`gh api repos/<owner>/<repo>/pulls -f title=... -f head=... -f base=... -F body=@<file>`. If the user also asked
to watch it until its checks pass, continue with `/bmode shipping`.

Do not post a follow-up PR comment unless it serves the user's request. When a
comment is needed, use the `leaving-pr-comments` skill.
