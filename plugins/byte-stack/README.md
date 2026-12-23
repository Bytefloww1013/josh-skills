# Byte Stack

Run **bmode** to route a task to an engineering playbook. The plugin also includes engineering principles, documentation and review helpers, and a session handoff skill. Playbooks that scope work or write prose call the in-your-own-words, technical-writing and unslop skills. Markdown files, issue and PR bodies and commit messages go through technical-writing and then unslop, and text a user of the product sees goes through unslop. Git and Python 3.9+ are required for asset lookup and initialization. Repositories can use the bundled playbooks immediately.

See the [Byte Stack changelog](CHANGELOG.md) for per-version changes.

## Install

| Host | Install | Invoke |
| --- | --- | --- |
| Claude Code | `claude plugin marketplace add Bytefloww1013/josh-skills`, then `claude plugin install byte-stack@josh-skills` | `/byte-stack:bmode`, `/byte-stack:audit`, `/byte-stack:capture-playbook`, `/byte-stack:extract-assets`, `/byte-stack:issue-queue`, and `/byte-stack:init` |
| Antigravity CLI | `agy plugin install /path/to/josh-skills/plugins/byte-stack` | Select `bmode`, `audit`, `capture-playbook`, `extract-assets`, `issue-queue`, or `init` from `/skills`. |
| Codex CLI | `codex plugin marketplace add /path/to/josh-skills`, then `codex plugin add byte-stack@josh-skills` | Select `$byte-stack:bmode`, `$byte-stack:audit`, `$byte-stack:capture-playbook`, `$byte-stack:extract-assets`, `$byte-stack:issue-queue`, or `$byte-stack:init` from the skill picker. Codex also exposes init as the plugin's onboarding skill on supported clients. |
| Individual skills | `npx skills add Bytefloww1013/josh-skills --skill bmode` | Select the installed skill. Add init separately to scaffold a checkout. |

For a branch under development, use its absolute checkout path in either marketplace add command. Start or reload the host session after installation as required. In each target repository run init explicitly to create tracked placeholders for the four asset directories. Repeating init preserves user files. No installation or session hook scaffolds a repository.

## Work on pull requests

- Use `takeover` to finish another author's PR and preserve their credit.
- Use `file-pr` to write the title and body under `opening-a-pr`.
- Use `leaving-pr-comments` to attribute and check comments before posting.
- Only you can start `catch-up` to decide whether to resume or drop an old thread.

These skills come from [tstack at `b4260d887cf22bd26617cdf86847138577d46414`](https://github.com/t3dotgg/tstack/tree/b4260d887cf22bd26617cdf86847138577d46414/skills). Copyright (c) 2026 Theo Browne. See [NOTICE](NOTICE) for the MIT license.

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

From the target checkout, inspect requests using the script in the **installed** bmode skill:

```sh
python3 "<bmode directory>/scripts/assets.py" list-playbooks
python3 "<bmode directory>/scripts/assets.py" resolve playbooks investigation.md
python3 "<bmode directory>/scripts/assets.py" expand playbooks refactoring
python3 "<bmode directory>/scripts/assets.py" resolve workflows pre-review.md
python3 "<bmode directory>/scripts/assets.py" --owner "<docs-review directory>" resolve references criteria.md
```

`list-playbooks` prints one line per playbook: its key, its `Use when` description and where the file is, `repo` or `bundled`. `list <kind>` prints the same for any kind. Both commands leave out a file they can't use, print one `warning: skipped <file>: <reason>` line for it on stderr, and exit `0`. A broken repo file also hides the bundled file with the same key, because `resolve` doesn't fall back to it. A playbook or workflow key may leave off `.md`, and `resolve` and `expand` add it. `expand playbooks <key>` prints the resolved playbook line first. It then prints one line for each entry in the optional comma-separated frontmatter keys (`skills`, `principles`, and `optional-companions`), with its status (`installed` or `missing`) and its `SKILL.md` path when installed. Without `--strict`, `expand` exits `0` when a skill is `missing` so selective `bmode` installs can follow portable steps. Pass `--strict` to exit `1` if any declared skill is `missing`. The final example checks `.byte-stack/references/docs-review/criteria.md`, then `references/criteria.md` in docs-review. Its criteria are optional. Bmode's own keys are unprefixed. New workflows, references and scripts become reachable when a playbook or skill names them. Host, user and checkout rules apply to every asset.

`resolve references subagents` looks for `subagents` in the repo and then in the bundle. If neither has that exact key and the key has no suffix, it tries `subagents.md` in the same order. Script keys must match exactly.

## Capture a verified workflow

During a `bmode` run, if a verified task uncovers repeatable repo-specific choreography not covered by an existing playbook, `bmode` offers a single-line `y/N` prompt to save it into `.byte-stack/playbooks/` or `.byte-stack/workflows/`. Create `.byte-stack/.no-capture-prompt` to disable automatic prompts in a repository. You can also invoke `capture-playbook` explicitly after a verified run.

Captured files use flat YAML frontmatter (`schema-version: 1`, `kind`, `key`, `use-when`, `managed-by`, `content-sha256`), which `assets.py` reads alongside legacy `Use when: ` lines. From the target checkout, preview, write, and validate using the deterministic CLI inside the installed `bmode` skill:

```sh
python3 "<bmode directory>/scripts/capture_playbook.py" write --stdin --dry-run < payload.json
python3 "<bmode directory>/scripts/capture_playbook.py" write --stdin < payload.json
python3 "<bmode directory>/scripts/capture_playbook.py" validate .byte-stack/playbooks/release-notes.md
```

Repeat identical runs are no-ops (`unchanged`). Clean updates to unmodified generated files require `--update`. Manually edited or hand-authored files exit `3` with a diff unless `--force` is passed explicitly. If another program creates or changes the file after `write` has read it, `write` keeps that file and exits `3`. The next section names the one remaining limit, an edit that lands in the last step. See the [capture decision](../../docs/adr/byte-stack-capture.md).

## Extract repository assets

Invoke `extract-assets` to scan the calling Git worktree and propose `.byte-stack/` assets (`playbooks/`, `workflows/`, `references/`, and `scripts/`) from CI pipelines, task runners, scripts, steering files, ADRs, directives, quality configs, and Git hooks.

The skill separates read-only scanning (`inventory`) from validated previews and writes (`write`) via a JSON Schema (`schema`). From the target checkout:

```sh
python3 "<extract-assets directory>/scripts/extract_assets.py" inventory
python3 "<extract-assets directory>/scripts/extract_assets.py" schema
python3 "<extract-assets directory>/scripts/extract_assets.py" write --stdin --dry-run --json < candidates.json
python3 "<extract-assets directory>/scripts/extract_assets.py" write --stdin --approve playbooks/release-notes.md --json < candidates.json
```

`inventory` skips symlinks, submodules, vendored/build directories, secret-named files (including `.env*` segments), and machine-local files/directories without reading them, walks `.byte-stack/` with unbuffered reads under the same exclusions and `--max-files`/`--max-bytes` budget, and prints compact sorted JSON by default (`--pretty` for indented output). `write` checks tracked provenance against the same structured extractors as `inventory`, deduplicates against bundled `byte-stack` catalogs, existing `.byte-stack/` files, earlier batch entries, and steering files, delegates `playbooks/` and `workflows/` to `capture_playbook.py`, and writes `references/` and `scripts/` atomically without adding managed markers. Non-`dry-run` writes require explicit per-ID `--approve <id>`. An `exists-identical` rerun is a no-op (mtime preserved) and needs no extra flag beyond `--approve <id>`; other non-`new` verdicts require their own per-ID flag (`--update`, `--override-bundled`, `--allow-duplicate` for steering/catalog duplicates, or `--force` for differing files only). Creates are no-clobber; both `extract_assets.py` and `capture_playbook.py` hold an advisory `fcntl.flock` lock on the target's parent directory (leaving no sidecar file) around the final check and `os.replace`, while an external non-cooperating edit landing in that last step can be lost. Writes are per-file atomic; an unexpected I/O error mid-run can leave earlier files written. See the [extract decision](../../docs/adr/byte-stack-extract.md).

## Work a queue of issues

Invoke `issue-queue` with a repo and either a number of issues or a list of issue numbers. It runs each issue in its own fresh child, one after another, and keeps only the queue and one result line per issue in the coordinator's context. The coordinator fills `references/child-brief.md` for each child, and the child opens one PR and returns one line: `PR <full URL>, head <SHA>, checks and reviews <state>, findings <outcomes>`, or `BLOCKED #<N>: <reason>`. When a local `Bytefloww1013/home-repo` checkout is available, the coordinator and child use its shared standards, model table, and optional helper scripts; otherwise they fall back to the target repo's own rules and default models. The coordinator merges a PR only with the user's approval, after the merge gate (`merge_gate.py`) exits 0 and every required check passes on the returned head SHA. Missing acceptance criteria, a blocked child, or a PR still red after two fix attempts stops the queue. The skill is manual only.

## Audit a skill or the plugin

Invoke `/byte-stack:audit <skill>` to audit one byte-stack skill, `/byte-stack:audit bmode` to audit all of `bmode`, `/byte-stack:audit bmode <playbook>` to audit one bundled playbook (bare name, no `.md`), or `/byte-stack:audit --full` to audit every skill and agent in the plugin. The skill is manual only.

Options: `--full` audits the whole plugin and takes no skill name; `--paid` allows the opt-in measured eval step (off by default); `--approve` skips the y/n approval prompt and applies changes uncommitted in a source checkout only; `--help` (or `-h`) prints the fixed help text verbatim and exits.

Two bundled delegates support the audit under `agents/`: `auditor` runs the Markdown-only judgment pass against a snapshot and applies approved non-removal refactors after approval, and `refuter` tries to refute each judgment finding from only its claim, quote, and location. On hosts without named agents or delegates, the coordinator follows the same briefs inline and marks the report `inline, not independent`.

`audit.py` writes the snapshot, static report, filled briefs, patches, and `report.md` into a `RUN_DIR` outside any Git checkout. On an installed copy, nothing is tested, measured, or applied even with `--approve`.

## Plugin drift checks

Long `bmode` runs can outlive a plugin update or an edit to external rule files (`AGENTS.md`, `CLAUDE.md`, `.claude/rules/*.md`, or a cross-repo standards file). Record the loaded state at run start and check it at each issue boundary. The [merge gate](#merge-gate) runs the same check before each merge.

```sh
python3 "<bmode directory>/scripts/assets.py" record --out run/manifest.json --watch AGENTS.md
python3 "<bmode directory>/scripts/assets.py" check --manifest run/manifest.json
python3 "<bmode directory>/scripts/assets.py" check --scan run --json
```

`record` hashes `SKILL.md`, every file under `playbooks/`, `workflows/`, `references/` and `scripts/`, each `--watch` file (by the path given, so a retargeted rule symlink counts as changed) and every installed `byte-stack` root it finds, alongside the loaded root, host, version and commit when known. `check` compares those hashes against every installed `byte-stack` root it finds — Claude Code's `$CLAUDE_CONFIG_DIR/plugins/installed_plugins.json` (default `~/.claude/plugins/installed_plugins.json`, falling back to `claude plugin list --json` when unreadable) and Codex's `${CODEX_HOME:-~/.codex}/plugins/cache/*/byte-stack/*/skills/bmode` — reports added, changed and removed files, flags `.orphaned_at` markers and changed `--watch` files, and rejects pinned `plugins/cache/<marketplace>/<plugin>/<version>/` paths under `--scan` (default: the manifest's directory, skipping the manifest itself, symlinks, binaries and files over 1 MiB). A different install path with identical `bmode` files and no `.orphaned_at` is clean; a source checkout skips the registry comparison and uses hashes only. Exit codes: `0` when clean, `1` on drift or a pinned path (hard-stop, re-read changed files from the new root, apply any new gate and re-record), `2` on a usage, I/O or registry error, including an unreadable directory under `--scan` or in an asset tree, and a recorded root that is gone with no current install of its plugin to compare (stop and report as unknown). Before a merge, run the merge gate instead: it includes this check.

Directory scans skip saved logs: files named `<name>.log` that have no execute bit and sit outside any `bin/` folder at or below the scan root. To scan a saved log, name it directly with `--scan check.log`.

An install difference recorded at run start, such as an older copy on another host, does not fail the check if its hashes stay the same. Clean checks print only the loaded version and root. Use `--verbose` to show `recorded (not new)` differences or `--json` to read them in `known`. Drift reports always show these differences. A new install root, a changed installed root, a changed loaded root and an `.orphaned_at` marker on the loaded root fail the check, and so does any difference in the Claude Code install of the loaded plugin that applies to the project (a project-scope record whose project contains `--project` wins over user scope, the rule the hook uses; `--project` defaults to `$CLAUDE_PROJECT_DIR`, else `--cwd`, so pass the session project when running from another worktree) when it has replaced the loaded root, even if recorded. `record` exits 1 in that case and lists the differing files instead of recording them as known. To recover when the loaded root was replaced (`record` exits 1 with `superseded by:`, or `check` reports `orphaned:`), re-read each changed file from the new root it names, then use that root as the `<bmode directory>` for every later `record`, `resolve` and `check`, starting with a new `record` to the same manifest:

```sh
python3 "<new bmode directory>/scripts/assets.py" record --out run/manifest.json --watch AGENTS.md
python3 "<new bmode directory>/scripts/assets.py" check --manifest run/manifest.json
```

In Claude Code, `/reload-plugins` loads the new root, after which the loaded `<bmode directory>` is the new one. Name the manifest's path in any handoff so session pickup can check it.

A shell helper can find the loaded bmode directory at run time with `bmode="$(python3 "$assets" root)"`, where `$assets` points to the loaded `assets.py`. This prints the same directory as `check` without a manifest, on one line. Use it instead of globbing plugin cache directories.

## Merge gate

Run one command right before a merge. It runs the review check, then the drift check, then reads the PR again and judges its newest state:

```sh
python3 "<bmode directory>/scripts/merge_gate.py" <PR URL> --manifest run/manifest.json
```

It prints every review on the head, every comment since the head commit and each unresolved thread. After those come the drift check, the verdict, and the points that a script can't judge: your approval, a recorded outcome for each finding, and whether every check you expect has started. When GitHub still asks for an approving review, or reports that a branch rule blocks the merge, the gate adds that as a point to confirm. The command never merges. It has these exit codes:

- `0`: both checks pass. It prints the head commit and a merge command locked to that commit.
- `1`: something blocks the merge, such as an unresolved thread, a running check, a change request, a merge conflict, a branch that a rule wants updated first, plugin drift or a head that moved while the checks ran. It also blocks while GitHub has not worked out whether the PR merges cleanly. It prints each blocker and what to do next, with the recovery steps for drift.
- `2`: a check could not run, so the result is unknown. Don't merge. The message names the cause, such as a missing sign-in or a rate limit, and never repeats the text of a `gh` error. A PR with more comments since the head commit than one query returns (50) also gives `2`.

`--manifest`, `--scan` and `--project` go to `assets.py check`. Without `--manifest`, the gate says which parts of the drift check it skipped. `--method merge` or `--method rebase` changes the merge command from the default squash. `--json` prints the result as JSON. If you save the output in the run folder, give the file a `.log` name, because the drift check skips log files and reports any other text file that holds a versioned plugin cache path.

Each `gh` call stops after 60 seconds and the drift check after 120. To change a limit, set `BYTE_STACK_GH_TIMEOUT` or `BYTE_STACK_DRIFT_TIMEOUT` to a number of seconds.

A repository can replace the review check with its own `.byte-stack/scripts/pr_review_status.py`. Run the gate from a folder in that repository. The gate then reads the PR with that copy and says so in its output. Start the copy from the bundled `pr_review_status.py`: the gate needs its `fetch`, `assess` and `render` functions, and every field that `assess` returns. Put an added rule in `assess`, and add its text to `blockers`: the gate does not run the `main` function of the copy. If the copy does not load, or lacks one of these, the gate exits with `2`. After a byte-stack update, compare the copy with the new bundled file. The gate itself is always the bundled one.

## Host differences

Claude Code loads the `byte-agent`, `auditor`, and `refuter` delegates, its handoff guard, its plugin-drift guard (`hooks/plugin-drift-guard.py`) and its claims gate (`hooks/claims-guard.py`). The plugin-drift guard warns once per session and installed version on `SessionStart` and `UserPromptSubmit` when an installed copy lags the current install record, and once per session and newest version when the loaded copy is older than the newest byte-stack its marketplace offers. That check reads the marketplace clone and its remote HEAD, fetched at most once per `BYTE_STACK_UPDATE_CHECK_HOURS` (default 24; `0` turns the fetch off), so a stale clone still shows a newer release, and the warning names the `claude plugin marketplace update` and `claude plugin update` commands. It denies writing a local versioned `byte-stack` cache path (under `~/.claude`, `~/.codex`, `$CLAUDE_CONFIG_DIR` or `$CODEX_HOME`) into a script file on `PreToolUse` (`Write|Edit`, warning in Markdown, briefs and for cache-shaped text of unclear origin such as a URL), and on `PreToolUse` (`Bash`) denies only a literal write of such a path (`echo`/`printf` or a heredoc redirected into a file, `tee`, one of these under `sh -c`, or `sed -i` whose `s` replacement or addressed `a`/`i`/`c` text holds the path and no command substitution; a quoted heredoc body counts as literal). It warns on other commands that may write one, such as any other `sed -i`, inline interpreter code or a redirected program's output, and on stale versions; `check --scan` catches the resulting file. It never denies a read, and normal `python3 "<loaded root>/scripts/assets.py"` calls stay silent. The hook imports its matcher, registry reader, install selection and hash diff from `skills/bmode/scripts/assets.py` and stays silent if that import fails. Set `BYTE_STACK_ALLOW_PINNED_PATHS=1` to permit a deliberate pin.

The claims gate (`hooks/claims-guard.py`, `PreToolUse` on `Bash`) checks the facts in a post before `gh` sends it, in every session with the plugin enabled. For `gh issue create`, `gh issue comment`, `gh issue edit`, `gh pr create`, `gh pr comment`, `gh pr edit` and `gh pr review` (also `gh issue new` and `gh pr new`; `gh pr create --dry-run` is left alone), a `--body-file <file>` post (or `--body "$(cat <file>)"`) needs `<file>.claims` beside it, and the hook re-runs `skills/bmode/scripts/check_claims.py` from the post's checkout: every CHECK must be one of the read-only forms listed in `claims.md` (such as `git grep`, `rg`, `gh api` GET or `jq`), checked before any runs and run with a minimal environment, and must exit 0, every QUOTE must match word for word, every `JUDGEMENT` needs an upheld claims-refuter verdict in `<file>.refuter.md`, and every URL, `#N`, advisory id, version, commit SHA and `path:line` in the title or body must appear as the same whole token on a claim line. An inline body (`--body`, a heredoc, `--body-file -`) is refused when it holds a URL, advisory id, version, SHA or `path:line`, and allowed otherwise; a body the hook can't read (a variable or another command's output) is refused. It follows a leading `cd`, an env prefix and `sh -c`, and leaves every other command alone. The contract and examples are in `skills/bmode/references/claims.md`. The hook has a 300-second timeout above the checker's 240-second budget, so a slow CHECK is refused, not let through. It exits 0 and stays silent on malformed input, an unparseable command or a missing `check_claims.py`, and makes no network call itself; only a claim's CHECK does. Set `CLAIMS_GUARD=0` to turn it off. It does not see `gh` run inside a script, `gh api`, or other hosts, which run `check_claims.py` by hand as the `gen-issue` skill and the `autopilot-full`, `opening-a-pr`, and `orchestrate` playbooks direct.

`assets.py record` and `assets.py check` are portable across hosts, covering Claude Code and Codex version discovery plus manifest hash checks everywhere. The automatic plugin-drift hook is Claude Code only, like the handoff guard. A run on a host without hooks (or with hooks disabled) that also ignores the playbook step is not covered.

Antigravity exposes `byte-agent`, `auditor`, and `refuter` for delegation. Codex skills use the host's available delegation mechanism and pass the worktree and filled brief. A brief carries any playbook it needs and must never hold a versioned plugin cache path. All hosts can invoke byte-handoff manually. Automatic handoff uses Claude Code's transcript, compaction settings and hook response format and is registered only on that host.

The guard uses the supplied context limit (`CLAUDE_CODE_MAX_CONTEXT_TOKENS` or `HANDOFF_WINDOW`), an explicit extended-context suffix, or a conservative 200,000-token estimate. It respects the host's extended-context opt-out and configured compaction threshold. Without window information it can notify early on large sessions and allows compaction to proceed. A checkout with its own registered guard continues to use that copy.

In every main-thread session the handoff guard limits what a tool call returns:

- **Bash.** When a command exits 0, the guard cuts a result over `HANDOFF_OUTPUT_AT` bytes (default 4096) to its first 3 KB and last 1 KB.
- **Read.** The guard caps a Read at 200 lines. A Read of a whole report returns only the report's `## Summary` block, when the report is under `runs/` or `reports/` and the block is valid (at most 12 lines).

The guard does not check Bash commands for report reads. A shell read of a report, such as `cat`, returns up to the Bash cap when the command exits 0. Claude Code runs no `PostToolUse` hook for a failed command, so the guard does not cut the output of a command that exits non-zero. To read only the summary from a shell, run `check-report.py --summary`. `HANDOFF_OUTPUT_AT=0` turns off the Bash cap and the 200-line Read cap, and then nothing limits a shell read of a report. `HANDOFF_AT=0` turns off the whole guard. Like the rest of the automatic handoff this is Claude Code only.

The pre-push review skill is `review-loop`. Delegation inherits the host default or honors a supported user or repo selection. Council review can use independent reviewers on the same provider.

## Package maintenance

Claude Code, Antigravity and Codex read one shared version from the `version` field of their three `plugin.json` manifests. The release workflow (`.github/workflows/byte-stack-release.yml`) bumps that version after each byte-stack change reaches `main`. Keep the three skill sets in one source directory. Codex declares its own hook list to prevent discovery of the Claude Code hooks. See [Codex plugin packaging](https://developers.openai.com/plugins/build/plugins) and the [asset discovery decision](../../docs/adr/byte-stack-assets.md).

Run `bash scripts/verify.sh` from the source checkout. It runs every byte-stack and arch-skills check. `bash scripts/verify.sh --help` lists its options.

For an opt-in end-to-end check, run `python3 tests/check_byte_stack_claude_live.py` with a signed-in Claude Code CLI. It uses four model turns, installs into a temporary profile, and verifies tool results for both playbook origins and two init runs.

## Performance scan

The repository includes a local performance scan under `tests/perf/` that measures the offline Byte Stack hooks and scripts from real runs (`merge_gate.py`, `pr_review_status.py` and `run_dir_usage.py` are excluded) using `hyperfine` 1.19.0 and a C launcher (`tests/perf/ru.c`). It scores 32 categories across 8 groups and 4 metrics, stores per-category high-water marks in `${XDG_STATE_HOME:-$HOME/.local/state}/byte-stack-perf/baseline.json`, and exits 1 if any category regresses past its calibrated noise fence. None of `tests/perf/` ships in the installed plugin. See the [performance scan guide](../../tests/perf/README.md) for setup, calibration, and verification commands.
