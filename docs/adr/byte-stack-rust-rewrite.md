# Moving the byte-stack tooling to Rust

- **Status:** Accepted
- **Date:** 2026-12-30
- **Decision type:** Type 1 (one-way door: the language, the shared crate and the committed programs are costly to change once the tools depend on them)
- **Deciders:** Repo maintainer; agent-drafted: yes
- **Scope:** `Cargo.toml`, `crates/**`, `plugins/byte-stack/skills/{bmode,extract-assets}/bin/**`, `plugins/arch-skills/hooks/bin/**`, `scripts/{verify,stage-plugin-bins}.sh`, `.github/workflows/{verify,byte-stack-release}.yml`
- **Issues:** #235 built the base, #236 replaced the hooks, #237 replaced the command-line tools, and #238 cut over the docs and tests and removed the retired Python scripts. #246 replaced the hook of arch-skills. The core takes in #209 and #217.
- **Supersedes:** the Python rule in [byte-stack-assets.md](byte-stack-assets.md), [byte-stack-capture.md](byte-stack-capture.md) and [byte-stack-extract.md](byte-stack-extract.md), for each script on the day that its Rust version replaces it. Their other decisions stay.

## Context and forces

Before this rewrite, `plugins/byte-stack/` held 20 Python files. Several of them carried their own copy of the Git environment cleanup, the shell reader, the report summary reader, the fixed error texts and the subprocess timeouts. On Claude Code, each Bash call started three Python processes before the command ran. Issue #235 measured a median of about 72 ms for calls that need no action.

Four facts limit the answer:

1. Claude Code, Antigravity and Codex copy the plugin's files. None of them runs a build step when it installs a plugin.
2. A user can install only the `bmode` skill or only the `extract-assets` skill, without the plugin around it.
3. `tests/test_byte_stack_distribution.py` refuses private names, model names, home paths and pinned cache paths in the package. `rg` skips the content of a binary file, so that scan alone would not see a program.
4. The release workflow merges its own version-bump PR without a review, because `.github/scripts/byte_stack_release.py` proves that the PR changes only the version fields and the changelog.

## Decision

1. **All new tooling in this repository is written in Rust.** Authors follow Microsoft's Pragmatic Rust Guidelines through `msrust`. `plugins/arch-skills/skills/`, `skills/`, `evals/` and `tests/perf/` keep their Python and Bash as a separate legacy scope, until an issue moves them. #236 replaced the hooks, #237 replaced the command-line tools, and #238 cut over the docs and tests and removed the retired Python scripts under `plugins/byte-stack/`. #246 replaced `plugins/arch-skills/hooks/pre_pr_reminder.py`.
2. **One Cargo workspace at the root.** Crates are flat folders under `crates/`. The workspace sets edition 2024, Rust 1.89, every dependency version and every lint. `unsafe_code` is `forbid`. CI builds with 1.89, so a newer feature fails there.
3. **`byte-stack-core` owns the shared logic.** The programs parse arguments and print, and the crate holds every rule that two of them need.

	| Module | Owns |
	| --- | --- |
	| `git` | `clean_git_env`, and the Git calls with a time limit |
	| `safety` | `FixedError`, `SafeLabel`, the home-path rule with its web URL exemption, the secret patterns and the redaction |
	| `fs_safe` | Path checks that refuse symlinks, SHA-256, atomic JSON, and `write_asset` with its lock |
	| `assets` | Frontmatter, asset keys, the catalog, playbook capture, pinned cache paths, installs and drift |
	| `shell` | One shell reader for all guards, `gh` and `sed` arguments, and the list of commands that a CHECK may run |
	| `report` | The report template, the `## Summary` block and the report check |
	| `claims` | The facts in a post, the claims file, verdicts and digests |
	| `hook` | The hook input and output of Claude Code and Antigravity |
	| `proc` | Programs with a time limit, a fixed `PATH` and fixed error texts |

	`json` writes the same bytes as Python's `json.dumps`, which the digests need. `launcher` finds an installed program.
4. **An error is fixed text by type.** `FixedError` takes a `&'static str`, a number or a `SafeLabel`. A caller can't put an argument or a file's content into it by accident.
5. **Five direct dependencies.** Each one needs a reason, and a new one needs a change to this table.

	| Crate | Why |
	| --- | --- |
	| `fancy-regex` | The home-path, version and pin rules use look-around, which `regex` leaves out |
	| `rustix` | `flock`, `openat` and process groups without `unsafe` code in this repository |
	| `serde_json` | Hook input, manifests and reports, with the order of keys kept |
	| `sha2` | Content hashes and digests |
	| `sha1` | Git blob IDs |

6. **One program answers every hook event.** `crates/byte-stack-hook` holds the guards and their tests. The package `crates/byte-stack` holds the programs, and `byte-stack-hook` is the first one. The guards share one read of the input and one parse of the command. A denial wins, and a fault of the program lets the tool run. Claude Code and Antigravity use the same program, and Codex registers no hook. The program checks claims directly through `byte-stack-core::claims`.

	arch-skills installs without byte-stack, so it has its own program, `crates/arch-skills-hook`. It only reminds the agent about `pr-erosion-check`. On Claude Code it adds context. On Antigravity it denies the first call for each conversation and commit, because Antigravity drops the text of an allowed call.
7. **The compiled programs are committed.** The repository's owner allowed this for #235, for each program under 50 MB. They live in `plugins/byte-stack/skills/bmode/bin/<os>-<arch>/`, inside the `bmode` skill, so that a selective install gets them too. `linux-x86_64`, built for `x86_64-unknown-linux-gnu` on Ubuntu, is the only platform that a PR has to commit. `linux-aarch64`, `darwin-x86_64` and `darwin-aarch64` are optional, and a missing one never blocks a PR. The program of arch-skills lives in `plugins/arch-skills/hooks/bin/<os>-<arch>/` under the same rules, which #246 asked for.
8. **`bash scripts/stage-plugin-bins.sh` builds and places them.** The release profile strips symbols and uses link-time optimization with one codegen unit. The script replaces the build machine's paths and writes `bin/SHA256SUMS`. The same commit and Rust version give the same bytes. Commit the programs in the PR that changes their code. A version-bump PR never holds one, so the proof in the release script stays as it is.
9. **A POSIX `sh` launcher finds the program.** `bmode/bin/launch.sh` and `extract-assets/bin/launch.sh` are the same file. The launcher sets `BYTE_STACK_PLUGIN_ROOT` and `BYTE_STACK_BMODE_DIR` from its own place, and runs the first program that it finds:

	1. `BYTE_STACK_BIN`, or `BYTE_STACK_HOOK_BIN` for the hooks. The value has to be the absolute path of an executable file. Any other value is an error, not a reason to look further.
	2. `<bmode>/bin/<os>-<arch>/`.
	3. `target/release/`, then `target/debug/`, in a checkout of this repository.
	4. The absolute folders on `PATH`, for a program from `cargo install --locked --git https://github.com/Bytefloww1013/josh-skills byte-stack`.

	With no program, `byte-stack` exits with 127 and names the install command. `byte-stack-hook` exits with 0, so that a host without a program still works.

	`extract-assets` alone holds no programs. It uses the ones of a `bmode` skill beside it, or `PATH`.

## The repository's own review check

Previously `merge_gate.py` imported `.byte-stack/scripts/pr_review_status.py` from the repository that it checked. That copy replaced the bundled check, so it could report a blocked PR as clear. A Rust program can't import a Python module either. #237 replaced the import with this contract:

1. The bundled GitHub check always runs first. Its result decides whether the PR is blocked.
2. The repository's own check runs only with `--allow-repo-check`. Without the option, the gate says that it found the file and didn't run it.
3. The own check is an executable regular file at `.byte-stack/scripts/pr_review_status` with any extension. A symlink, or two files that match, is an error.
4. The gate runs it directly, not through a shell, in the root of the repository. It has a time limit and a cleaned Git environment. Standard input is one JSON object: `{"schema_version": 1, "pr": <number>, "repo": "<owner>/<name>", "head": "<sha>"}`.
5. Standard output is one JSON object: `{"schema_version": 1, "head": "<sha>", "blockers": ["<text>"]}`. The `head` has to equal the one in the input.
6. The gate adds the blockers to its own. An empty list adds nothing. No field can remove a blocker, or turn a failed or unknown bundled result into a pass.
7. A non-zero exit, a timeout, a different `head` or output of another shape makes the result `unknown`, with exit code 2. The gate prints a fixed text for it, and never the output of the check.

A repository with a Python copy keeps its extra rules by turning them into a program that prints the JSON. It drops its copy of the GitHub calls.

## Options that were not taken

- **Only `cargo install`.** Every user would need a Rust toolchain, and the plugin would do nothing until they had one.
- **Download a release on first use.** A hook would then fetch and run a program from the network, and would need its own signature check.
- **Commit all four platforms in each PR.** One Ubuntu machine can't build the macOS programs without Apple's SDK, so each PR would wait for other machines.
- **Keep Python and share a module.** That removes the copies, and leaves the start-up time of three interpreters for each Bash call.

Committed programs have a cost. Each code change adds a few megabytes to the Git history for good. A reviewer also can't read a binary, so the repeatable build is what lets them compare it with the source.

## Boundary connascence

| # | Crossing elements | Type | Locality | Degree | Verdict | Guard / Fix |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `launch.sh` and `launcher.rs` | Algorithm | Two languages | 2 | OK | `tests/it/launcher.rs` runs both on the same folders |
| 2 | The two copies of `launch.sh` | Value | Sibling skills | 2 | OK | A test compares their bytes, because a selective install copies one skill |
| 3 | `launch.sh`, `stage-plugin-bins.sh` and the distribution test on `<os>-<arch>` | Name | Repository | 3 | OK | The test refuses a folder with another name |
| 4 | `byte-stack-core` and the retired Python scripts | Algorithm | Two languages | 2 | Retired | #236, #237 and #238 deleted the retired Python scripts under `plugins/byte-stack/` |
| 5 | A repository's own review check and the merge gate | Name + Type | Cross-process | 2 | OK | `schema_version`, and a result of `unknown` for any other shape |
| 6 | `MAX_BULLETS` in `.github/scripts/byte_stack_release.py` and `crates/byte-stack-release/src/changelog.rs` | Value | Two languages | 2 | OK | Release tests re-parse every written changelog entry |
| 7 | The `launch.sh` of byte-stack and the one of arch-skills | Algorithm | Sibling plugins | 2 | OK | Each has its own tests. They differ in the variable that names a program, the folders and the answer without a program |

## Fitness functions

| ID | Checks | Command | Where |
| --- | --- | --- | --- |
| `FF-RUST-1` | Format, lints, unit tests, hostile neighbours, linear time on long input, no panic on random text | `cargo fmt --all --check && cargo clippy --locked --all-targets --all-features -- -D warnings && cargo test --locked` | Local + CI |
| `FF-RUST-2` | Each binary in the two plugins is under 50 MB, holds no private name, home path or pinned cache path, and matches `SHA256SUMS`. The stage script gives the same bytes in two folders | `python3 tests/test_byte_stack_distribution.py && python3 tests/test_arch_skills_distribution.py` | Local + CI |
| `FF-RUST-3` | `scripts/verify.sh` runs the Rust commands and fails when one of them fails | `python3 tests/test_verify_script.py` | Local + CI |

## Revisit when

- The committed programs add more than about 500 MB to the Git history. A signed download would then be worth its cost.
- A host starts to run a build step at install.
- `byte-stack-core` takes more than a minute to build in CI, or a program needs only a small part of it. Split the crate then.
