# Byte Stack

Run **bmode** to route a task to an engineering playbook. The plugin also includes engineering principles, documentation and review helpers, and a session handoff skill. Playbooks that scope work or write prose call the in-your-own-words, technical-writing and unslop skills. Markdown files, issue and PR bodies and commit messages go through technical-writing and then unslop, and text a user of the product sees goes through unslop. Asset lookup, initialization and every other command need Git and the compiled `byte-stack` program. The plugin ships that program for Linux on x86-64. On another platform, install it with `cargo install --locked --git https://github.com/Bytefloww1013/josh-skills byte-stack`. Repositories can use the bundled playbooks immediately.

See the [Byte Stack changelog](CHANGELOG.md) for per-version changes.

## Install

| Host | Install | Invoke |
| --- | --- | --- |
| Claude Code | `claude plugin marketplace add Bytefloww1013/josh-skills`, then `claude plugin install byte-stack@josh-skills` | `/byte-stack:bmode`, `/byte-stack:audit`, `/byte-stack:capture-playbook`, `/byte-stack:extract-assets`, `/byte-stack:issue-queue`, and `/byte-stack:init` |
| Antigravity CLI | `agy plugin install /path/to/josh-skills/plugins/byte-stack` | Select `bmode`, `audit`, `capture-playbook`, `extract-assets`, `issue-queue`, or `init` from `/skills`. |
| Codex CLI | `codex plugin marketplace add /path/to/josh-skills`, then `codex plugin add byte-stack@josh-skills` | Select `$byte-stack:bmode`, `$byte-stack:audit`, `$byte-stack:capture-playbook`, `$byte-stack:extract-assets`, `$byte-stack:issue-queue`, or `$byte-stack:init` from the skill picker. Codex also exposes init as the plugin's onboarding skill on supported clients. |
| Individual skills | `npx skills add Bytefloww1013/josh-skills --skill bmode` | Select the installed skill. The program is inside `bmode`, so install `bmode` with any other skill that runs a command, such as init. |

For a branch under development, use its absolute checkout path in either marketplace add command. Start or reload the host session after installation as required. In each target repository run init explicitly to create tracked placeholders for the four asset directories. Repeating init preserves user files. No installation or session hook scaffolds a repository.

## Work on pull requests

- Use `takeover` to finish another author's PR and preserve their credit.
- Use `file-pr` to write the title and body and file the PR, on its own or as part of `opening-a-pr`.
- Use `leaving-pr-comments` to attribute and check comments before posting.
- Only you can start `catch-up` to decide whether to resume or drop an old thread.

These skills come from [tstack at `b4260d887cf22bd26617cdf86847138577d46414`](https://github.com/t3dotgg/tstack/tree/b4260d887cf22bd26617cdf86847138577d46414/skills). Copyright (c) 2026 Theo Browne. See [NOTICE](NOTICE) for the MIT license.

## Bundled playbooks and workflows

Bmode ships 17 playbooks and 2 workflows:

| Task | Playbooks |
| --- | --- |
| Build and change | `feature`, `bug-fix`, `refactoring`, `new-migration`, `authoring-a-skill` |
| Plan and answer | `multi-phase-plan`, `investigation` |
| Review and land | `code-review`, `opening-a-pr`, `shipping`, `autopilot-full` |
| Measure and diagnose | `perf-issue`, `eval`, `runtime-forensics`, `visual-parity` |
| Sessions | `session-pickup`, `worktree-cleanup` |

`workflows/merge-gate.md` holds the merge gate's exit codes, what to do with each review finding, and how to merge. `workflows/manifest-drift.md` holds the steps for recording the plugin state and recovering when it changes. Playbooks and skills point to these files.

To pause a session, use the `byte-handoff` skill. To list the current files, run `list-playbooks` and `list workflows` as the next section shows.

## Add a repository playbook

After running init, create `.byte-stack/playbooks/release-notes.md`:

```markdown
# Release notes

Use when: Prepare release notes for a tagged version.

Identify the previous tag, read the intervening commits, and group user-visible changes by feature or fix. Cite the commits.
```

Ask bmode to run `release-notes.md`, or describe the task. Add `.byte-stack/playbooks/investigation.md` to replace the bundled investigation. A same-key override can inherit the bundled trigger. Give a new playbook its own `Use when: ` line for automatic routing.

| Kind | Use |
| --- | --- |
| `playbooks/` | Task entry points with routing descriptions |
| `workflows/` | Reusable procedures named by a step |
| `references/` | Criteria, documentation and brief templates |
| `scripts/` | Commands selected by an authorized step |

Lookup uses the current worktree root, including in a subdirectory or linked worktree. Lookup ignores the environment variables `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR` and `GIT_OBJECT_DIRECTORY`. A missing local key falls through to the installed skill. Without a Git checkout, lookup uses the bundle. An invalid local override produces a diagnostic. Asset discovery reads filenames and Markdown descriptions; selecting a script never runs it. Only use scripts from a trusted checkout and apply the normal host permissions.

From the target checkout, inspect requests with the launcher in the **installed** bmode skill. It finds the program and runs it. `byte-stack <tool> --help` prints a tool's usage, and in these docs a bare `byte-stack <tool>` stands for the launcher call:

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack assets list-playbooks
sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve playbooks investigation.md
sh "<bmode directory>/bin/launch.sh" byte-stack assets expand playbooks refactoring
sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve workflows merge-gate.md
sh "<bmode directory>/bin/launch.sh" byte-stack assets --owner "<docs-review directory>" resolve references criteria.md
```

`list-playbooks` prints one line per playbook: its key, its `Use when` description and where the file is, `repo` or `bundled`. `list <kind>` prints the same for any kind. Both commands leave out a file they can't use, print one `warning: skipped <file>: <reason>` line for it on stderr, and exit `0`. A broken repo file also hides the bundled file with the same key, because `resolve` doesn't fall back to it. A playbook or workflow key may leave off `.md`, and `resolve` and `expand` add it. `expand playbooks <key>` prints the resolved playbook line first. It then prints one line for each entry in the optional comma-separated frontmatter keys (`skills`, `principles`, and `optional-companions`), with its status (`installed` or `missing`) and its path when installed: a skill's `SKILL.md`, or a principle's card in `references/principles/`. A repo's own `.byte-stack/references/principles/<slug>.md` wins over the bundled card. Without `--strict`, `expand` exits `0` when a skill is `missing` so selective `bmode` installs can follow portable steps. Pass `--strict` to exit `1` if any declared skill is `missing`. The final example checks `.byte-stack/references/docs-review/criteria.md`, then `references/criteria.md` in docs-review. Its criteria are optional. Bmode's own keys are unprefixed. New workflows, references and scripts become reachable when a playbook or skill names them. Host, user and checkout rules apply to every asset.

`resolve references subagents` looks for `subagents` in the repo and then in the bundle. If neither has that exact key and the key has no suffix, it tries `subagents.md` in the same order. Script keys must match exactly.

## Capture a verified workflow

During a `bmode` run, if a verified task uncovers repeatable repo-specific choreography not covered by an existing playbook, `bmode` offers a single-line `y/N` prompt to save it into `.byte-stack/playbooks/` or `.byte-stack/workflows/`. Create `.byte-stack/.no-capture-prompt` to disable automatic prompts in a repository. You can also invoke `capture-playbook` explicitly after a verified run.

Captured files use flat YAML frontmatter (`schema-version: 1`, `kind`, `key`, `use-when`, `managed-by`, `content-sha256`), which `byte-stack assets` reads alongside legacy `Use when: ` lines. From the target checkout, preview, write, and validate using the deterministic CLI inside the installed `bmode` skill:

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack capture-playbook write --stdin --dry-run < payload.json
sh "<bmode directory>/bin/launch.sh" byte-stack capture-playbook write --stdin < payload.json
sh "<bmode directory>/bin/launch.sh" byte-stack capture-playbook validate .byte-stack/playbooks/release-notes.md
```

Repeat identical runs are no-ops (`unchanged`). Clean updates to unmodified generated files require `--update`. Manually edited or hand-authored files exit `3` with a diff unless `--force` is passed explicitly. If another program creates or changes the file after `write` has read it, `write` keeps that file and exits `3`. The next section names the one remaining limit, an edit that lands in the last step. See the [capture decision](../../docs/adr/byte-stack-capture.md).

## Extract repository assets

`extract-assets` is a separate maintenance command that only you start. No playbook runs it. It surveys a whole repository, while `capture-playbook` saves the one workflow that a run has just proven.

Invoke `extract-assets` to scan the calling Git worktree and propose `.byte-stack/` assets (`playbooks/`, `workflows/`, `references/`, and `scripts/`) from CI pipelines, task runners, scripts, steering files, ADRs, directives, quality configs, and Git hooks.

The skill separates read-only scanning (`inventory`) from validated previews and writes (`write`) via a JSON Schema (`schema`). From the target checkout:

```sh
sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets inventory
sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets schema
sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --dry-run --json < candidates.json
sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --approve playbooks/release-notes.md --json < candidates.json
```

`inventory` skips symlinks, submodules, vendored/build directories, secret-named files (including `.env*` segments), and machine-local files/directories without reading them, walks `.byte-stack/` with unbuffered reads under the same exclusions and `--max-files`/`--max-bytes` budget, and prints compact sorted JSON by default (`--pretty` for indented output). `write` checks tracked provenance against the same structured extractors as `inventory`, deduplicates against bundled `byte-stack` catalogs, existing `.byte-stack/` files, earlier batch entries, and steering files, delegates `playbooks/` and `workflows/` to `byte-stack capture-playbook`, and writes `references/` and `scripts/` atomically without adding managed markers. Non-`dry-run` writes require explicit per-ID `--approve <id>`. An `exists-identical` rerun is a no-op (mtime preserved) and needs no extra flag beyond `--approve <id>`; other non-`new` verdicts require their own per-ID flag (`--update`, `--override-bundled`, `--allow-duplicate` for steering/catalog duplicates, or `--force` for differing files only). Creates are no-clobber; both `byte-stack extract-assets` and `byte-stack capture-playbook` hold an advisory `flock` lock on the target's parent directory (leaving no sidecar file) around the final check and the rename, while an external non-cooperating edit landing in that last step can be lost. Writes are per-file atomic; an unexpected I/O error mid-run can leave earlier files written. See the [extract decision](../../docs/adr/byte-stack-extract.md).

## Work a queue of issues

Invoke `issue-queue` with a repo and either a number of issues or a list of issue numbers. It follows bmode's `autopilot-full` playbook and both bundled workflows. It runs each issue in its own fresh child, one after another, and keeps only the queue and one result line per issue in the coordinator's context. The coordinator fills `references/child-brief.md` for each child, and the child opens one PR and returns one line: `PR <full URL>, head <SHA>, checks and reviews <state>, findings <outcomes>`, or `BLOCKED #<N>: <reason>`. When a local `Bytefloww1013/home-repo` checkout is available, the coordinator and child use its shared standards, model table, and optional helper scripts; otherwise they fall back to the target repo's own rules and default models. The coordinator merges a PR only with the user's approval, after the merge gate (`byte-stack merge-gate`) exits 0 and every required check passes on the returned head SHA. Missing acceptance criteria, a blocked child, or a PR still red after two fix attempts stops the queue. The skill is manual only.

## Audit a skill or the plugin

Invoke `/byte-stack:audit <skill>` to audit one byte-stack skill, `/byte-stack:audit bmode` to audit all of `bmode`, `/byte-stack:audit bmode <playbook>` to audit one bundled playbook (bare name, no `.md`), or `/byte-stack:audit --full` to audit every skill and agent in the plugin. The skill is manual only.

Options: `--full` audits the whole plugin and takes no skill name; `--paid` allows the opt-in measured eval step (off by default); `--approve` skips the y/n approval prompt and applies changes uncommitted in a source checkout only; `--help` (or `-h`) prints the fixed help text verbatim and exits.

Two bundled delegates support the audit under `agents/`: `auditor` runs the Markdown-only judgment pass against a snapshot and applies approved non-removal refactors after approval, and `refuter` tries to refute each judgment finding from only its claim, quote, and location. On hosts without named agents or delegates, the coordinator follows the same briefs inline and marks the report `inline, not independent`.

`byte-stack audit` writes the snapshot, static report, filled briefs, patches, and `report.md` into a `RUN_DIR` outside any Git checkout. On an installed copy, nothing is tested, measured, or applied even with `--approve`.

## Plugin drift checks

Long `bmode` runs can outlive a plugin update or an edit to external rule files (`AGENTS.md`, `CLAUDE.md`, `.claude/rules/*.md`, or a cross-repo standards file). Record the loaded state at run start and check it at each issue boundary. The [merge gate](#merge-gate) runs the same check before each merge.

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack assets record --out run/manifest.json --watch AGENTS.md
sh "<bmode directory>/bin/launch.sh" byte-stack assets check --manifest run/manifest.json
sh "<bmode directory>/bin/launch.sh" byte-stack assets check --scan run --json
```

`record` hashes `SKILL.md`, every file under `playbooks/`, `workflows/`, `references/` and `scripts/`, each `--watch` file (by the path given, so a retargeted rule symlink counts as changed) and every installed `byte-stack` root it finds, alongside the loaded root, host, version and commit when known. `check` compares those hashes against every installed `byte-stack` root it finds — Claude Code's `$CLAUDE_CONFIG_DIR/plugins/installed_plugins.json` (default `~/.claude/plugins/installed_plugins.json`, falling back to `claude plugin list --json` when unreadable), Codex's `${CODEX_HOME:-~/.codex}/plugins/cache/*/byte-stack/*/skills/bmode`, and Antigravity's `$GEMINI_HOME/config/plugins`, `~/.gemini/config/plugins`, T3 Code Antigravity provider homes (`~/.t3/userdata/providers/antigravity/*/config/plugins`), and `<project>/.agents/plugins` — reports added, changed and removed files, flags `.orphaned_at` markers and changed `--watch` files, and rejects pinned `plugins/cache/<marketplace>/<plugin>/<version>/` paths under `--scan` (default: the manifest's directory, skipping the manifest itself, symlinks, and `.git` and `__pycache__` folders). A different install path with identical `bmode` files and no `.orphaned_at` is clean; a source checkout skips the registry comparison and uses hashes only. Exit codes: `0` when clean, `1` on drift or a pinned path (hard-stop, re-read changed files from the new root, apply any new gate and re-record), `2` on a usage, I/O or registry error, including an unreadable directory under `--scan` or in an asset tree, and a recorded root that is gone with no current install of its plugin to compare (stop and report as unknown). Before a merge, run the merge gate instead: it includes this check.

A scan reads every file of any type and size, saved logs included. Keep output that can hold a versioned plugin cache path, such as a saved merge gate, outside the folders that the check scans. `record` does not hash `bin/`, so a changed program alone is not reported as drift.

An install difference recorded at run start, such as an older copy on another host, does not fail the check if its hashes stay the same. Clean checks print only the loaded version and root. Use `--verbose` to show `recorded (not new)` differences or `--json` to read them in `known`. Drift reports always show these differences. A new install root, a changed installed root, a changed loaded root and an `.orphaned_at` marker on the loaded root fail the check, and so does any difference in the Claude Code install of the loaded plugin that applies to the project (a project-scope record whose project contains `--project` wins over user scope, the rule the hook uses; `--project` defaults to `$CLAUDE_PROJECT_DIR`, else `--cwd`, so pass the session project when running from another worktree) when it has replaced the loaded root, even if recorded. `record` exits 1 in that case and lists the differing files instead of recording them as known. To recover when the loaded root was replaced (`record` exits 1 with `superseded by:`, or `check` reports `orphaned:`), re-read each changed file from the new root it names, then use that root as the `<bmode directory>` for every later `record`, `resolve` and `check`, starting with a new `record` to the same manifest:

```sh
sh "<new bmode directory>/bin/launch.sh" byte-stack assets record --out run/manifest.json --watch AGENTS.md
sh "<new bmode directory>/bin/launch.sh" byte-stack assets check --manifest run/manifest.json
```

In Claude Code, `/reload-plugins` loads the new root, after which the loaded `<bmode directory>` is the new one. Name the manifest's path in any handoff so session pickup can check it.

A shell helper can find the loaded bmode directory at run time with `bmode="$(sh "$launch" byte-stack assets root)"`, where `$launch` points to the loaded `bin/launch.sh`. This prints the same directory as `check` without a manifest, on one line. Use it instead of globbing plugin cache directories.

## Merge gate

Run one command right before a merge. It runs the review check, then the drift check, then reads the PR again and judges its newest state:

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> --manifest run/manifest.json
```

It prints every review on the head, every comment since the head commit and each unresolved thread. After those come the drift check, the verdict, and the points that a program can't judge: your approval, a recorded outcome for each finding, and whether every check you expect has started. When GitHub still asks for an approving review, or reports that a branch rule blocks the merge, the gate adds that as a point to confirm. The command never merges. It has these exit codes:

- `0`: both checks pass. It prints the head commit and a merge command locked to that commit.
- `1`: something blocks the merge, such as an unresolved thread, a running check, a change request, a merge conflict, a branch that a rule wants updated first, plugin drift or a head that moved while the checks ran. It also blocks while GitHub has not worked out whether the PR merges cleanly. It prints each blocker and what to do next, with the recovery steps for drift.
- `2`: a check could not run, so the result is unknown. Don't merge. The message names the cause, such as a missing sign-in or a rate limit, and never repeats the text of a `gh` error. A PR with more comments since the head commit than one query returns (50) also gives `2`.

`--manifest`, `--scan` and `--project` go to `byte-stack assets check`. Without `--manifest`, the gate says which parts of the drift check it skipped. `--method merge` or `--method rebase` changes the merge command from the default squash. `--json` prints the result as JSON. Save the output outside the run folder, because the drift check reports every file there that holds a versioned plugin cache path.

Each `gh` call stops after 60 seconds, and the drift check and the repository's own check after 120. To change a limit, set `BYTE_STACK_GH_TIMEOUT`, `BYTE_STACK_DRIFT_TIMEOUT` or `BYTE_STACK_REPO_CHECK_TIMEOUT` to a number of seconds.

A repository can add its own check: one executable regular file at `.byte-stack/scripts/pr_review_status`, with any extension. The bundled check always runs first, and the own check can add blockers but never remove one. Run the gate from a folder in that repository and pass `--allow-repo-check`. Without that option, the gate says that it found the file and does not run it.

The gate starts the file directly, not through a shell, in the root of the repository. The file reads one JSON object from standard input and prints one to standard output:

```json
{"schema_version": 1, "pr": 12, "repo": "owner/name", "head": "<sha>"}
{"schema_version": 1, "head": "<the same sha>", "blockers": ["The changelog has no entry."]}
```

An empty `blockers` list adds nothing. The gate exits with `2` when the file is a symlink, when two files match, or when the check fails, times out, names another head or prints another shape. A repository with a copy of the old bundled script keeps its extra rules by turning them into such a program.

## Host differences

Claude Code loads the `byte-agent`, `auditor`, and `refuter` delegates. Antigravity exposes the same three for delegation. Codex skills use the host's available delegation mechanism and pass the worktree and filled brief. A brief carries any playbook it needs and must never hold a versioned plugin cache path.

### The hook program

One Rust program, `byte-stack-hook`, runs every guard. The host starts it once per event through `skills/bmode/bin/launch.sh byte-stack-hook`. If two guards answer the same event, a denial wins. The program exits with 0 and says nothing when the input is empty or malformed, or when the machine has no program for its platform.

| Host | Manifest | Guards |
| --- | --- | --- |
| Claude Code | `hooks/hooks.json` | Handoff guard, plugin-drift guard, claims gate |
| Antigravity | `hooks.json` | Plugin-drift guard, claims gate |
| Codex | None | None. Run `byte-stack assets check` and `byte-stack check-claims` by hand |

`PreToolUse` on Claude Code and `run_command` on Antigravity have a 300-second timeout, because a claims check can take up to 240 seconds. Every other event has 10 seconds.

A project can't turn a guard off. The program ignores `HANDOFF_AT=0`, `HANDOFF_OUTPUT_AT=0`, `CLAIMS_GUARD=0` and `BYTE_STACK_ALLOW_PINNED_PATHS=1` when they come from the project's `.claude/settings.json` or `.claude/settings.local.json`. Set them in your own settings or in the environment.

### The plugin-drift guard

The guard warns in two cases:

- The loaded copy is not the installed one. It warns once per session and installed version.
- The loaded copy is older than the newest byte-stack that its marketplace offers. It warns once per session and newest version, and names the `claude plugin marketplace update` and `claude plugin update` commands.

The second check reads the marketplace clone and the remembered result of its last fetch. A background process fetches at most once per `BYTE_STACK_UPDATE_CHECK_HOURS` (default 24), so no event waits for the network, and a later event reports what it found. `0` turns the check off. On Antigravity, the guard compares the loaded copy with the other installs on the machine.

The guard also denies writing a versioned `byte-stack` cache path into a script file, with a file tool or a shell command such as `echo`, `tee`, a heredoc or `sed -i`. It only warns for Markdown, for a path of unclear origin such as a URL, and for a command that may write such a path. `byte-stack assets check --scan` catches the resulting file. The guard never denies a read. Set `BYTE_STACK_ALLOW_PINNED_PATHS=1` to permit a deliberate pin.

### The claims gate

The gate checks the facts in a post before `gh` sends it, in every session with the plugin enabled. It covers these commands:

- `gh issue create`, `gh issue comment` and `gh issue edit`.
- `gh pr create`, `gh pr comment`, `gh pr edit` and `gh pr review`. It leaves `gh pr create --dry-run` alone.
- `gh api` calls that write the title or body of an issue, a pull request, a comment or a review, and GraphQL mutations that write such text. Calls that change only labels, state or a merge pass.

A post with a body file needs `<file>.claims` beside the file. The gate checks claims directly through `byte-stack-core` from the post's checkout, and refuses the post when a claim fails or a fact has no claim. `skills/bmode/references/claims.md` holds the contract and examples. Inline text passes only when it holds no URL, advisory id, version, commit SHA or `path:line`.

The gate reads the command as the shell does. It follows `cd`, an environment prefix, wrappers such as `sh -c`, and a variable with a literal value. It refuses a post in these cases:

- The shell computes a part that the gate has to read.
- The same command can still change the body after the check. Write the body in one command and post it in the next.

Set `CLAIMS_GUARD=0` to turn the gate off. It does not see `gh` inside a script file. It also can't tell whether another program in the same command changes the body. On a host without hooks, run `byte-stack check-claims` by hand.

### The handoff guard

The handoff guard runs only on Claude Code, because it needs that host's transcript and compaction settings. All hosts can invoke byte-handoff manually.

The guard uses the supplied context limit (`CLAUDE_CODE_MAX_CONTEXT_TOKENS` or `HANDOFF_WINDOW`), an explicit extended-context suffix, or a conservative 200,000-token estimate. It respects the host's extended-context opt-out and configured compaction threshold. Without window information it can notify early on large sessions and allows compaction to proceed. A checkout with its own copy of the old script guard in `.claude/hooks/` uses that copy only when the project's settings run it and its content is the last script guard that byte-stack released.

In every main-thread session the handoff guard limits what a tool call returns:

- **Bash.** When a command exits 0, the guard cuts a result over `HANDOFF_OUTPUT_AT` bytes (default 8192, at least 1024) to its first three quarters and its last quarter. Standard output and standard error share the limit. The notice asks for a rerun into a scratch file, which you then read in slices.
- **Read.** The guard caps a Read at 300 lines. A Read of a whole report returns only the report's `## Summary` block, when the report is under `runs/` or `reports/` and the block is valid (at most 12 lines).

The guard does not check Bash commands for report reads. A shell read of a report, such as `cat`, returns up to the Bash cap when the command exits 0. Claude Code runs no `PostToolUse` hook for a failed command, so the guard does not cut the output of a command that exits non-zero. To read only the summary from a shell, run `byte-stack check-report --summary <report.md>`. `HANDOFF_OUTPUT_AT=0` turns off the Bash cap and the 300-line Read cap, and then nothing limits a shell read of a report. `HANDOFF_AT=0` turns off the whole guard.

The pre-push review skill is `review-loop`. Delegation inherits the host default or honors a supported user or repo selection. Council review can use independent reviewers on the same provider.

## Package maintenance

Claude Code, Antigravity and Codex read one shared version from the `version` field of their three `plugin.json` manifests. The release workflow (`.github/workflows/byte-stack-release.yml`) bumps that version after each byte-stack change reaches `main`. Keep the three skill sets in one source directory. Codex declares its own hook list to prevent discovery of the Claude Code hooks. See [Codex plugin packaging](https://developers.openai.com/plugins/build/plugins) and the [asset discovery decision](../../docs/adr/byte-stack-assets.md).

Run `bash scripts/verify.sh` from the source checkout. It runs every byte-stack and arch-skills check. `bash scripts/verify.sh --help` lists its options.

For an opt-in end-to-end check, run `python3 tests/check_byte_stack_claude_live.py` with a signed-in Claude Code CLI. It uses four model turns, installs into a temporary profile, and verifies tool results for both playbook origins and two init runs.

## Performance scan

The repository includes a local performance scan under `tests/perf/` that measures the Byte Stack programs from real runs, with a fake `gh` for the merge gate using `hyperfine` 1.19.0 and a C launcher (`tests/perf/ru.c`). It scores 32 categories across 8 groups and 4 metrics, stores per-category high-water marks in `${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/baseline.json`, and exits 1 if any category regresses past its calibrated noise fence. None of `tests/perf/` ships in the installed plugin. See the [performance scan guide](../../tests/perf/README.md) for setup, calibration, and verification commands.
