# arch-skills

Six skills that help a coding agent keep a codebase sound. The first four share one library of principles (connascence, coupling metrics, erosion vectors, contracts, fitness functions, severity) and a project profile for bphs-connect.

| Skill | Use it when |
|---|---|
| `arch-skills:architecture-decision-review` | You must choose between design options before you build. Output: options, connascence table, decision, ADR. |
| `arch-skills:pr-erosion-check` | A PR or branch is ready for review, or an agent says it is done. Output: merge verdict with file:line findings, including scope against the linked issue. |
| `arch-skills:architecture-review-report` | You have a plan, spec, RFC or GitHub issues to review. Output: element-by-element report with severity and cited principle. |
| `arch-skills:repo-navigability-audit` | You want to know how easily an agent or a new person finds their way in a repo. Output: scored audit with fixes. |
| `arch-skills:state-machine-audit` | You want the implicit state machines in an app found, mapped and checked for paths to invalid states. Output: findings report with Mermaid diagrams. Read-only. |
| `arch-skills:user-flow-mapper` | You want a user's journey for one task mapped. Output: Mermaid diagrams for approval, then mockups, a clickable prototype and a UX report. |

Claude loads a skill by itself when the task fits its description. You can also call one by name, for example `/arch-skills:pr-erosion-check 41`.

## Install

Keep the `version` field identical in `.claude-plugin/plugin.json`, `.antigravity-plugin/plugin.json`, and `.codex-plugin/plugin.json`. The scripts need Python 3.9 or later (standard library only). `pr-erosion-check` uses `git` and, for PRs, `gh`.

### Claude Code

```
claude plugin marketplace add Bytefloww1013/josh-skills
claude plugin install arch-skills@josh-skills
```

To try it without installing, from the josh-skills root: `claude --plugin-dir plugins/arch-skills`.

### Antigravity

```
agy plugin install /path/to/josh-skills/plugins/arch-skills
```

The plugin installs on Antigravity as it is: `.antigravity-plugin/plugin.json` is its manifest and `hooks.json` at the plugin root holds its Antigravity hooks. Antigravity never loads `hooks/hooks.json` (Claude Code's hooks), and `agy plugin validate` warns about that file.

### Codex

```
codex plugin marketplace add /path/to/josh-skills
codex plugin add arch-skills@josh-skills
```

Codex installs the six skills from `.codex-plugin/plugin.json` and does not load the pre-PR reminder hook. The Codex manifest sets `"hooks": {"hooks": {}}` so Codex does not fall back to Claude Code's `hooks/hooks.json`. Run `pr-erosion-check` directly from the skill picker (for example `$arch-skills:pr-erosion-check`) before you open a PR.

## The hook

`hooks/pre_pr_reminder.py` reminds the agent to run `pr-erosion-check` when it is about to open a PR. It never blocks the command. It covers two forms:

- `gh pr create` anywhere in the command line.
- A wrapper script whose file name ends in `pr-create.sh`, run as the command word of a subcommand, directly or after `VAR=value`, `bash`/`sh` (also as `/bin/bash`) and their options (`-e`, `-o pipefail`) or `env` and its options (`-u NAME`, `-C DIR`) (for example `bash scripts/pr-create.sh --title t` or `./scripts/pr-create.sh`). A command that only names the file, such as `cat scripts/pr-create.sh`, `rg pr-create.sh`, `echo x > scripts/pr-create.sh` or `printf '%s\n' '|' scripts/pr-create.sh`, gets no reminder.

The script splits the command line into subcommands at `;`, `&`, `|`, `&&`, `||`, `|&`, brackets and line breaks, outside quotes. It skips `#` comments and heredoc bodies.

Each harness runs it its own way:

- Claude Code: `hooks/hooks.json` runs it as a `PreToolUse` hook through two handlers, because an `if` holds one permission rule. `if: "Bash(gh pr create*)"` runs the script as it is. `if: "Bash(*pr-create.sh*)"` runs it with `--wrapper`. It answers with `hookSpecificOutput.additionalContext`, and with empty stdout when no reminder applies. Claude Code runs both handlers when one command has both forms, or when a `gh pr create` mentions `pr-create.sh`. So the `--wrapper` run answers only when the command runs a wrapper and the first handler does not run. The script expects the first handler to run only for a subcommand at the start of the line, or after `;`, `&&`, `||`, `|` or a line break, whose text starts `gh pr create`, in a command line with no comment, heredoc, line continuation, substitution, brackets or compound command (`if`, `{ }`, loops). These are the shapes seen in real sessions. For any other shape it reminds from both handlers: two reminders, never none. One such shape is `GH_TOKEN=x gh pr create || bash scripts/pr-create.sh`, because Claude Code strips the `VAR=` before matching. The script keeps no state between the two runs.
- Antigravity: the root `hooks.json` runs it as a `PreToolUse(run_command)` hook and as a `PreInvocation` hook. Antigravity does not pass `reason` to the model when the decision is `allow`, so the `PreToolUse` call answers a plain `{"decision": "allow"}` and keeps the reminder in a file named after the conversation, under `$PLUGIN_DATA/pending-pr-reminders/` (the temp folder when `PLUGIN_DATA` is unset). Before the model's next call, the `PreInvocation` call sends it once as a system message and deletes the file; it also deletes kept reminders older than a day. When the reminder can't be kept (no `conversationId`, or the folder can't be written), the `PreToolUse` call answers `{"decision": "allow", "reason": ...}` instead.
- Codex: the hook does not run in Codex. `.codex-plugin/plugin.json` sets `"hooks": {"hooks": {}}` so Codex installs the six skills only and does not load Claude Code's `hooks/hooks.json`. Run `pr-erosion-check` directly before you open a PR.

In Claude Code and Antigravity, each PR takes its base from its own `--base`, `--base=` or `-B`, else origin's default branch (`origin/HEAD`). The values of `gh pr create`'s other options are skipped, so `--body '--base=x'` sets no base. It takes its repo from the last `cd` before it in the same shell (a `cd` inside `( ... )` stays there). After `env -C DIR` or `--chdir` the repo is unknown, so the hook reminds. Text such as `gh pr create` in a found PR command's own arguments (`--title 'Document gh pr create'`) does not count as another PR. The reminder is left out only when every PR the command opens is docs-only: every file its branch changes against its base is a doc file (`.md`, `.mdx`, `.markdown`, `.txt`, `.rst`, `.adoc`). It keeps the reminder on code-to-doc renames, and shows it whenever git can't tell (also for a base or `cd` that holds `$`). Any error ends the hook with exit 0, so it never fails the command.

Known gaps:

- A wrapper with another name (`create-pr.sh`, `open-pr.sh`), a shell alias or a function gets no reminder. Name the wrapper `*pr-create.sh`, or have the wrapper's docs ask for `pr-erosion-check`.
- A wrapper run inside a command string or a substitution (`bash -c 'scripts/pr-create.sh'`, `$(scripts/pr-create.sh)`, backquotes), or after other launchers (`timeout`, `nohup`, `exec`, `command`), gets no reminder. A `gh pr create` in those places still gets one, with an unknown base.

To turn it off, delete `hooks/hooks.json` (Claude Code) or the root `hooks.json` (Antigravity), or disable the plugin's hooks in your settings.

## Tests

Run `bash scripts/verify.sh` from the source checkout. It runs every arch-skills and byte-stack check. The distribution test installs the plugin in Codex when `codex` is on `PATH`, and runs `claude plugin validate` when `claude` is. The Antigravity install test needs `agy` on `PATH`. The install tests use an isolated `HOME`.

One check stays manual: the PR reminder hook in a real Claude Code session. The tests match the `if` rules in `hooks/hooks.json` with `fnmatch`, not with Claude's matcher. In a throwaway repo on a code branch, with a stub `scripts/pr-create.sh` that only echoes, run `claude -p --plugin-dir <josh-skills>/plugins/arch-skills --debug hooks --debug-file hooks.log --allowedTools Bash "Run: bash scripts/pr-create.sh --title t"`. `hooks.log` should show one `pre_pr_reminder.py --wrapper` line ending `provided additionalContext`. With `bash scripts/pr-create.sh --title t || gh pr create --title t`, both handlers run and only the one without `--wrapper` provides it.

## Editing

Edit the skills here, in `skills/<name>/`. There is no build step.

When you change `hooks.json` or a file in `hooks/` or `skills/`, set a higher version in the three `plugin.json` files (`.claude-plugin`, `.codex-plugin` and `.antigravity-plugin`). `scripts/verify.sh` fails if the version is not higher than the one on `main`. GitHub does not rerun the checks of an open pull request when `main` moves, so run them again before you merge one. A change to test files (`test_*.py`) alone needs no new version.

Each skill carries its own copy of the reference files and scripts it shares with the others, so it works when installed alone. `severity.md`, `fitness-functions.md` and `project-bphs-connect.md` are in all four review skills, and other files in two or three. `state-machine-audit` and `user-flow-mapper` share no files. When you change a shared file, change every copy, then run `plugins/arch-skills/check-copies.sh`. It names each file whose copies differ and exits 1 if any do.
