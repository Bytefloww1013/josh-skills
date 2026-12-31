### Install command:
```
npx skills add Bytefloww1013/josh-skills
```

### Plugins

`plugins/` holds Claude Code plugins, listed in `.claude-plugin/marketplace.json`. Install one with:

```
/plugin marketplace add Bytefloww1013/josh-skills
/plugin install byte-stack@josh-skills
```

To have a repo offer it to everyone who opens it, add to that repo's `.claude/settings.json`:

```json
{
  "extraKnownMarketplaces": {
    "josh-skills": { "source": { "source": "github", "repo": "Bytefloww1013/josh-skills" } }
  },
  "enabledPlugins": { "byte-stack@josh-skills": true }
}
```

- **byte-stack** routes repository tasks through portable playbooks, engineering principles and review skills. Claude Code is the primary host. The same package includes Antigravity and Codex manifests. Run the init skill in a target checkout to add optional repository-owned assets. Run `issue-queue` by hand to work a queue of issues, each in a fresh child, with a merge gate and stop rules. See [Byte Stack installation and usage](plugins/byte-stack/README.md).
- **arch-skills**: six architecture skills for agent-built code: `architecture-decision-review` (connascence and trade-offs before a design choice), `architecture-review-report` (evidence-based report on a plan, idea, or issues), `pr-erosion-check` (scope against the linked issue and agent anti-patterns), `repo-navigability-audit`, `state-machine-audit` (implicit state machines, invalid states, and a findings report), and `user-flow-mapper` (a user flow as Mermaid diagrams, then a prototype and UX report). Install it in Claude Code with `/plugin install arch-skills@josh-skills`, in Antigravity with `agy plugin install plugins/arch-skills`, or in Codex with `codex plugin marketplace add /path/to/josh-skills` and `codex plugin add arch-skills@josh-skills`. On Claude Code and Antigravity, the plugin also includes a reminder hook that suggests `pr-erosion-check` before `gh pr create`, T3 Code's `pull_request_create` or a wrapper script named `*pr-create.sh` (such as `bash scripts/pr-create.sh`). On Claude Code the hook only adds the reminder. On Antigravity it stops the first call for each commit, and the same call then works. A wrapper with another name gets no reminder. On Codex, the plugin installs the six skills only and does not load the reminder hook. See [arch-skills README](plugins/arch-skills/README.md).

### Checks

To run every check for byte-stack and arch-skills:

```
bash scripts/verify.sh
```

`scripts/verify.sh` holds the only list of the checks. The Antigravity install check runs in an isolated `HOME` and is skipped when `agy` is not on `PATH`. On each pull request, `.github/workflows/verify.yml` runs the script with `--ci`, which leaves out the checks that a shared runner can't run and prints the reason for each.

By default the script runs one check per core at the same time, up to 12. To set another number, pass `--jobs <n>`. Compiled Python goes to a temporary folder that the script removes when it ends.

`byte-stack audit` limits the text that an agent loads, and the checks fail when byte-stack goes over a limit. Each limit is a constant in `crates/byte-stack-cli/src/audit/checks.rs`:

| Text | Constant |
| --- | --- |
| One skill description | `DESCRIPTION_LIMIT` |
| All skill descriptions | `DESCRIPTION_BUDGET` |
| The descriptions of skills that a model can start | `MODEL_INVOCABLE_BUDGET` |
| The body of one `SKILL.md` | `BODY_LIMIT` |
| One bmode playbook with the skills and principles that it requires | `PLAYBOOK_LIMIT` |

The audit also reports a reference file that is longer than `REFERENCE_LIMIT` and has no contents list. The checks don't fail on that.

The checks need Rust 1.89 or later with `rustfmt` and `clippy`, and Python 3, Git and `rg`. To run only the Rust checks:

```
cargo fmt --all --check
cargo clippy --locked -- -D warnings
cargo test --locked
```

### Tooling

New tools in this repo are written in Rust, in the Cargo workspace at the root. `crates/byte-stack-core` holds the code that they share. The Python and Bash in `plugins/arch-skills/skills/`, `skills/`, `evals/` and `tests/perf/` stays as it is. The byte-stack tools in `plugins/byte-stack/` (#236, #237 and #238) and the hook of arch-skills (#246) are Rust programs built from `crates/`.

To read the Rust guidelines that this repo follows, install `msrust`:

```
cargo install --locked --git https://github.com/Bytefloww1013/ms-rust-cli ms-rust-cli
```

To use the plugins you don't need Rust. The byte-stack plugin holds compiled programs for Linux on x86_64, which `bash scripts/stage-plugin-bins.sh` builds. The [Rust decision](docs/adr/byte-stack-rust-rewrite.md) covers the other platforms.

### PR review

`.github/workflows/opencode-pr.yml` reviews this repo's pull requests with [ByteMark](https://github.com/Bytefloww1013/ByteMark), pinned to the commit SHA of its `v2.0.0` release tag. It needs the `ANTHROPIC_API_KEY` and `OPENCODE_API_KEY` Actions secrets. home-repo's `docs/agents/review-models.md` lists the models and how ByteMark picks one.

### BPHS

`bphs/` holds BrightPath Human Services work skills, one folder per skill.

- **bphs-ingest-cc**: turns a Chase card workbook (Transactions + Accounts tabs) into a Chase Bank bill-import CSV for QuickBooks (Bill Numbers `CHS-#####`), one line per short-code and program 600-611.
