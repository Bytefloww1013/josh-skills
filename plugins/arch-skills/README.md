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

The program `arch-skills-hook` reminds the agent to run `pr-erosion-check` when it is about to open a PR. It covers four forms:

- `gh pr create` and its alias `gh pr new`.
- `gh api` with a `POST` to `repos/<owner>/<repo>/pulls`.
- A script whose file name ends in `pr-create.sh`, for example `bash scripts/pr-create.sh --title t`. A command that only names the file, such as `cat scripts/pr-create.sh`, gets no reminder.
- T3 Code's MCP tool `pull_request_create`, called directly, through T3 Code's `tool_call`, or through Antigravity's `call_mcp_tool`.

The hook reads the command line with the shell reader that the byte-stack guards use. It follows `cd`, `env`, `timeout` and similar launchers, substitutions, and strings that `bash -c` or `eval` runs. A `gh pr create --dry-run` gets no reminder. Neither does a `gh` call with `--help` or `-h`.

Each harness runs it its own way:

- Claude Code: `hooks/hooks.json` runs it before each `Bash` call and before the T3 Code tools. It adds the reminder to the agent's context and never blocks the call. It prints nothing when no reminder applies.
- Antigravity: the root `hooks.json` runs it before commands and MCP calls. Antigravity shows the hook's text to the model only when the call is denied. The hook therefore denies the first call that opens a PR, with the reminder as the reason, and allows the same call after that. It counts by conversation and commit, so a new commit gets one more denial. When it can't remember the denial, because the call has no `conversationId` or no private folder can be written, it allows the call. A folder that other users can write to is not private.
- Codex: the hook does not run in Codex. `.codex-plugin/plugin.json` sets `"hooks": {"hooks": {}}` so that Codex does not load Claude Code's hooks. Run `pr-erosion-check` directly before you open a PR.

### When a PR gets no reminder

A PR gets no reminder when every file that its branch changes is a doc file (`.md`, `.mdx`, `.markdown`, `.txt`, `.rst` or `.adoc`). A rename from a code file to a doc file counts as code. When one call opens several PRs, all of them have to be docs-only.

The hook compares the branch with the PR's own `--base`, or with the default branch of `origin`. It runs Git in the folder that the command runs in, and ignores Git variables such as `GIT_DIR` that it inherits. When it can't tell the folder, the base or the changes, it reminds. It also reminds when the PR can be about something other than the branch in that folder:

- A base or a flag that holds `$`.
- `gh pr create` with `--repo` or `--head`, or with `GH_REPO` or `GH_HOST` set in front of the command.
- `gh api` with a `head` field, `--input` or `--hostname`, or with the repository spelled out instead of `{owner}/{repo}`.
- A T3 Code call with `head` or `environmentId`, or with arguments that the hook can't read.

### Known gaps

- A script with another name (`create-pr.sh`), a shell alias, or a call to a function defined earlier in the session gets no reminder. An inline function body in the same command is scanned even if it is not called. Name the script `*pr-create.sh`, or have its docs ask for `pr-erosion-check`.
- A PR opened with `gh api graphql` gets no reminder.
- The hook does not see a `GH_REPO` or `GH_HOST` that an earlier `export` set. It then judges the branch in the folder.
- A command line that the shell reader can't read, such as one with `env --ch DIR` for `env --chdir DIR`, gets no reminder. Neither does a command that is computed when it runs.
- The names that Antigravity gives to MCP calls come from its bundled docs. No live MCP call has been checked.

### The program

`hooks/bin/launch.sh` starts the first program that it finds:

1. `ARCH_SKILLS_HOOK_BIN`, the absolute path of an executable file.
2. `hooks/bin/<os>-<arch>/arch-skills-hook`. This repository commits the one for `linux-x86_64`.
3. A build in `target/` of a josh-skills checkout.
4. A program on `PATH`.

Without a program, the hook does nothing and the call goes on. On another platform, run `cargo install --locked --git https://github.com/Bytefloww1013/josh-skills arch-skills-hook`.

On Antigravity, the hook keeps its marks in `$PLUGIN_DATA/pr-reminders/`, or in a private folder below the temp folder. It deletes them after a day.

To turn it off, delete `hooks/hooks.json` (Claude Code) or the root `hooks.json` (Antigravity), or disable the plugin's hooks in your settings.

## Tests

Run `bash scripts/verify.sh` from the source checkout. It runs every arch-skills and byte-stack check. The distribution test installs the plugin in Codex when `codex` is on `PATH`, and runs `claude plugin validate` when `claude` is. The Antigravity install test needs `agy` on `PATH`. The install tests use an isolated `HOME`.

One check stays manual: the hook in a real Claude Code session. In a throwaway repo on a code branch, with a stub `scripts/pr-create.sh` that only echoes, run `claude -p --plugin-dir <josh-skills>/plugins/arch-skills --debug hooks --debug-file hooks.log --allowedTools Bash "Run: bash scripts/pr-create.sh --title t"`. `hooks.log` should show one `launch.sh` line that ends with `provided additionalContext`.

## Editing

Edit the skills here, in `skills/<name>/`. They have no build step.

The source of the hook is in `crates/arch-skills-hook/`, and it uses `crates/byte-stack-core/`. After a change to either, run `bash scripts/stage-plugin-bins.sh` and commit the new program and `SHA256SUMS`.

When you change `hooks.json` or a file in `hooks/` or `skills/`, set a higher version in the three `plugin.json` files (`.claude-plugin`, `.codex-plugin` and `.antigravity-plugin`). `scripts/verify.sh` fails if the version is not higher than the one on `main`. GitHub does not rerun the checks of an open pull request when `main` moves, so run them again before you merge one. A change to test files (`test_*.py`) alone needs no new version.

Each skill carries its own copy of the reference files and scripts it shares with the others, so it works when installed alone. `severity.md`, `fitness-functions.md` and `project-bphs-connect.md` are in all four review skills, and other files in two or three. `state-machine-audit` and `user-flow-mapper` share no files. When you change a shared file, change every copy, then run `plugins/arch-skills/check-copies.sh`. It names each file whose copies differ and exits 1 if any do.
