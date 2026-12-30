# josh-skills: notes for agents

Shared agent skills and Claude Code / Antigravity / Codex plugins (see `README.md`).

## CodeGraph

When `.codegraph/` exists at the repo root, use the `codegraph_explore` MCP tool (or `codegraph explore "<query>"` via shell) before `rg`/grep or reading files to locate symbols, trace call paths, check callers/blast radius, or read line-numbered symbol/file source. Fall back to direct file reads for non-indexed files (Markdown, JSON, config) and `rg` for literal text strings.

## Tooling

- Write all new tooling in Rust, as a crate under `crates/`. Follow the Microsoft guidelines through `msrust`, as the last section says.
- Look in `crates/byte-stack-core` before you write a helper. It holds the shared Git, path, secret, shell, report, claims, hook and subprocess code. Add shared logic there, not in a second place.
- When you route a file, pass both manifests: `msrust route --file <src> --file <crate>/Cargo.toml --file Cargo.toml`.
- Before you commit, run `cargo fmt --all --check`, `cargo clippy --locked -- -D warnings` and `cargo test --locked`. `bash scripts/verify.sh` runs them with every other check.
- When you change a byte-stack or arch-skills program, run `bash scripts/stage-plugin-bins.sh` and commit the result in the same PR. It stages the programs of both plugins for `linux-x86_64`, the only platform that a PR has to commit.
- `plugins/arch-skills/skills/`, `skills/`, `evals/` and `tests/perf/` are a separate legacy scope. Keep their Python and Bash, unless an issue moves them. Issues #236, #237 and #238 replaced the Python under `plugins/byte-stack/` with the Rust programs in `crates/`. Issue #246 did the same for the hook of arch-skills.
- A new dependency, or a change to how the programs reach a host, needs a change to [the Rust decision](docs/adr/byte-stack-rust-rewrite.md).

<!-- msrust:start -->
## Microsoft Pragmatic Rust Guidelines

Use the `msrust` command to read Microsoft's Pragmatic Rust Guidelines. The guidelines are embedded in the binary, so no network access is needed.

Before you write or review Rust:

1. Run `msrust route --task "<what you are about to do>" --repo .` for a task, or `msrust route --file src/lib.rs` for a file. It lists selected guidelines, selected topics (whole sections), and universal baseline guidelines.
2. Read each selected guideline with `msrust show <ID>`, for example `msrust show M-APP-ERROR`.
3. Browse each selected topic with `msrust list --topic <slug>`, or print it in full with `msrust show <slug>`.
4. Use `msrust search` for anything else, for example `msrust search <words>` or `msrust search <words> --full`.
5. Cite guideline ids, such as `M-APP-ERROR`, in review comments.
6. Prefer `--json` when parsing command output.

Commands:

- `msrust route --task "<what you are about to do>" --repo .` selects guidelines, topics, and baseline entries.
- `msrust route --file src/lib.rs` selects guidelines and topics for a file.
- `msrust show M-APP-ERROR` prints a guideline or topic by id or slug.
- `msrust search <words>` finds guidelines matching a question.
- `msrust search <words> --full` prints matching guidelines in full.
- `msrust list --topic universal` lists guideline ids, titles, and reasons.
- `msrust topics` lists topic slugs and counts.
- `msrust agents --write AGENTS.md` writes this block into a file.
- `msrust info` prints the tool version and embedded guidelines metadata.
- `msrust info --license` prints the guidelines license text.
<!-- msrust:end -->
