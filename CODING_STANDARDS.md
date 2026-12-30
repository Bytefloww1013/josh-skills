# Coding standards

Reviewers apply these rules to every diff in this repo. They are judgement calls; anything a test or script can check belongs in `tests/` instead.

## Safety guards

A **safety guard** is code that keeps secrets, home paths, unsafe paths or bad input out of files and output: an allowlist, an exemption, a redaction filter, a path check.

### Narrowing a guard ships with hostile-neighbour tests

A change that lets more input through a guard adds, for each newly allowed form, a test that a hostile neighbour of that form is still rejected. Pick the neighbours the form allows, for example the form followed by a shell separator (`|`, `;`, `&&`), the form with an empty or missing part (an empty host, no scheme), or the form with an escaped or encoded value.

When the guard's change relies on a sibling module (a constant or helper added in another script), add a test that runs it against the sibling without that change and shows it still works or fails with a clear message.

Why: in #29 an exemption for `https://` URLs passed its tests and let `curl https://host/x|/home/<name>/bin/` through, and it broke the skill against an older `bmode`.

### Output that may hold user input is fixed text

An error or log line that could contain a user's argument, a file's content or an environment value prints fixed text and names the input by its role, such as an option name, not by its value. Filtering a message after the fact is not enough: the library may escape the value first, so the filter misses it.

Why: in #29 an `argparse` error was filtered for argument values, and a value ending in a newline was echoed in escaped form.

## Tooling

### New tools are written in Rust

A diff that adds a script or a command-line tool adds it as Rust under `crates/`. Ask for these four things:

- The author ran `msrust route` for the changed files, and the PR names the `M-*` guidelines that shaped the design. Cite the ID in a review comment too, such as `M-APP-ERROR`.
- Logic that a second program needs is in `crates/byte-stack-core`. A copy of something that the crate already holds is a finding.
- `cargo fmt --all --check`, `cargo clippy --locked -- -D warnings` and `cargo test --locked` pass. A lint is turned off with `#[expect]` and a reason.
- A PR that changes a byte-stack or arch-skills program also commits the new `linux-x86_64` build from `scripts/stage-plugin-bins.sh`.

`plugins/arch-skills/skills/`, `skills/`, `evals/` and `tests/perf/` are legacy scope. A fix to a script there stays in its language. So does a small shell file that starts a Rust program or runs in CI.

Why: in #235 the byte-stack scripts held several copies of the same Git, shell and report code, and three Python processes started for each Bash call. [The Rust decision](docs/adr/byte-stack-rust-rewrite.md) has the details.

## Pull requests

### Only the release workflow's bump PR merges without approval

The byte-stack release workflow (`.github/workflows/byte-stack-release.yml`) opens a version-bump PR after each byte-stack change reaches `main`, runs the checks inside its own job, and merges the PR when they pass. That PR needs no approval from the user.

The rule covers only a bump PR that the release workflow opened from `release/byte-stack` in this repository, and whose diff changes the top-level `version` field of the three byte-stack manifests (`.claude-plugin`, `.codex-plugin` and `.antigravity-plugin` `plugin.json`) and adds one entry at the top of `plugins/byte-stack/CHANGELOG.md`, keeping every other byte of those files. The workflow checks the PR's author, head repository and diff in code before it merges. Every other PR needs the user's approval, including a version bump made by hand.

The workflow needs one repository setting: Actions may create pull requests (`can_approve_pull_request_reviews` in the Actions workflow permissions).

Why: in #105 each release follows from commits that were already reviewed and merged. GitHub holds the PR checks of a PR that `GITHUB_TOKEN` opens until someone approves the run, so the workflow runs the checks itself and merges without waiting.
