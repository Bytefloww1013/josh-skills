# Manifest drift

Use when: Starting a multi-issue or multi-merge run, or when `record`, `check` or the merge gate reports drift.

This is the one contract for recording the loaded plugin state, checking it, and recovering from drift. When a step names this file, resolve it with `byte-stack assets resolve workflows manifest-drift.md`.

A long run can outlive a plugin update or an edit to a rule file. The manifest shows which files changed, so that you read them again before you go on.

## Record at run start

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack assets record --out <manifest> [--watch <file> ...] [--project <session project dir>]
```

1. Run it at the run root of every multi-issue or multi-merge run.
2. Watch the rule files that exist: `AGENTS.md`, `CLAUDE.md`, `.claude/rules/*.md` and cross-repo standards.
3. From another worktree, add `--project <session project dir>` to `record`, `check` and the merge gate.
4. Name the manifest's path in any handoff.

Continue when `record` exits 0 and the manifest exists. On exit 1 with `superseded by:`, [switch the root](#switch-the-root). On exit 2, stop and report the error.

## Check at each boundary

Run this before each issue or stack layer. The merge gate runs the same check before a merge.

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack assets check --manifest <manifest> [--scan <run dir>] [--project <session project dir>]
```

- **Exit 0.** Continue.
- **Exit 1.** The plugin or a watched file changed, or a scanned file holds a pinned path. Don't start the next issue. [Recover](#recover), then check again until it exits 0.
- **Exit 2.** Stop and report the result as unknown.

## Recover

The merge gate prints these steps too.

1. Stop. Don't merge and don't start the next issue.
2. Fix each file that a `pinned:` line names, so that it holds no versioned plugin cache path.
3. If the check printed `orphaned:`, the loaded plugin was replaced. [Switch the root](#switch-the-root).
4. Read each changed or added file again from the new root, and each changed watched file. Apply any new gate.
5. Record the new state to the same manifest, or to a new one in a run folder outside the repository if the run has none. Name every file that the run already watched. Pass the manifest to the merge gate with `--manifest` from then on. If `record` exits 1 with `superseded by:`, switch to the root it names, read the files it lists, and record again there.
6. Report the version change.

If the merge gate found the drift, run the merge gate again.

## Switch the root

`record` names a new root after `superseded by:`. `check` names it on the `target:` line when it reports `orphaned:`.

1. Use the new root as `<bmode directory>` for every later `record`, `resolve`, `check` and merge gate, so that its own launcher and program run.
2. Read each listed changed or added file from the new root. Apply any new gate.
3. Run `record` again to the same manifest, and report the version change.

In Claude Code, `/reload-plugins` loads the new root.

## Keep pinned paths out

A pinned path is a versioned plugin cache path, `plugins/cache/<marketplace>/<plugin>/<version>/`. It breaks at the next plugin update.

- Never write one into a brief, a helper script or a saved file.
- In a helper script, find the loaded root with `bmode="$(sh "$launch" byte-stack assets root)"`, where `$launch` is the loaded `bin/launch.sh`.
- `--scan` reads every file of any type and size, saved logs included. Save output that can hold a pinned path, such as a merge gate, outside the run dir, for example in `<run dir>-gates`.

## What the check covers

`record` hashes `SKILL.md`, every file under `playbooks/`, `workflows/`, `references/` and `scripts/`, each watched file and each installed byte-stack root. It does not hash `bin/`, so a changed program alone is not drift. `--scan` skips the manifest itself, symlinks, `.git` and `__pycache__`.

## Pick up a session

If the handoff names a manifest, run the check above with it. Otherwise compare any recorded plugin version with the output of `byte-stack assets check`. Recover from any drift and read the changed files before you resume the first unfinished step.
