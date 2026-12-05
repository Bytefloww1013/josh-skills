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

- **byte-stack** routes repository tasks through portable playbooks, engineering principles and review skills. Claude Code is the primary host. The same package includes Antigravity and Codex manifests. Run the init skill in a target checkout to add optional repository-owned assets. See [Byte Stack installation and usage](plugins/byte-stack/README.md).
- **arch-skills**: six architecture skills for agent-built code: `architecture-decision-review` (connascence and trade-offs before a design choice), `architecture-review-report` (evidence-based report on a plan, idea or issues), `pr-erosion-check` (scope against the linked issue, agent anti-patterns) `repo-navigability-audit`, `state-machine-audit` (implicit state machines, invalid states and a findings report) and `user-flow-mapper` (a user flow as Mermaid diagrams, then a prototype and UX report). Install with `/plugin install arch-skills@josh-skills` (or `agy plugin install plugins/arch-skills` for Antigravity). Its hook reminds you to run the PR check before `gh pr create` or a wrapper script named `*pr-create.sh` (such as `bash scripts/pr-create.sh`) on both Claude Code and Antigravity and never blocks it. A wrapper with another name gets no reminder. See `plugins/arch-skills/README.md`.

To verify Antigravity installation and hook behavior in an isolated `HOME` (requires `agy` on `PATH`; exits `2` when missing):

```
python3 tests/test_antigravity_plugin_install.py
```

### Docs skills

`skills/Custom/` holds three standalone docs skills that work in any repo and under Claude Code, Codex and Antigravity. Each one quotes the repo word for word, drops what a script can't find, and has an independent subagent try to refute what is left. Their scripts need only Python 3.

- **byte-docs-review**: checks docs against the code they describe, for a PR (`pr`) or the whole repo (`full`), and posts what survives.
- **byte-docs-glossary**: builds, grows or audits a repo's `GLOSSARY.md`, writing nothing until the user approves.
- **byte-docs-add**: adds a how-to, directive, reference or skill doc in the repo's own folders and shape, after checking the repo doesn't already cover it.

Install them into a repo for all three agents (`.claude/skills/` for Claude Code, `.agents/skills/` for Codex and Antigravity):

```
npx skills add Bytefloww1013/josh-skills -s byte-docs-glossary -s byte-docs-review -s byte-docs-add -a claude-code -a codex -a antigravity --copy -y
```

Test them with `python3 tests/test_byte_docs_skills.py`.

### OpenCode PR review

`.github/workflows/opencode-review.yml` is a reusable workflow that reviews a pull request with OpenCode through [`dceoy/opencode-action`](https://github.com/dceoy/opencode-action) in review-only mode. It picks the model from the labels on the issues the PR closes (`Closes #N`) and on the PR itself:

| Label | Review starts at |
| --- | --- |
| `one-way-door` (wins over every other label) | Complex |
| `two-way-door` | Default |
| `refactor`, `feature` or `enhancement` with a large diff | Complex |
| a normal-size `refactor`/`feature`/`enhancement`, or no label | Default |

From Default, a failed run (provider error, rate limit, timeout, no review posted) moves to Fallback, then to Complex. A review that finds problems is a finished run. The `review` job's summary shows the labels it read, the tier it chose, and each tier's outcome.

Call it from a repo that has the [opencode-agent GitHub App](https://github.com/apps/opencode-agent) and an OpenCode service account that trusts the repo's GitHub OIDC token. Pin it to a commit SHA of this repo and pass the service account id as `opencode-client-id`:

```yaml
name: OpenCode PR review
on:
  pull_request:
    types: [opened, reopened, synchronize, ready_for_review]
permissions: {}
jobs:
  review:
    permissions:
      contents: read
      pull-requests: write
      issues: write
      id-token: write
      actions: read
    uses: Bytefloww1013/josh-skills/.github/workflows/opencode-review.yml@<commit SHA>
    with:
      opencode-client-id: <service account id>
```

The job needs `id-token: write` to sign in. It exchanges the GitHub OIDC token for an OpenCode token and passes that token to every tier as `OPENCODE_API_KEY`, so the repo stores no API key. The other inputs are optional: `default-model` (default `opencode-go/deepseek-v4.1-flash`), `fallback-model` (`opencode-go/glm-5.3`), `complex-model` (`opencode-go/kimi-k3.1-pro`), `large-diff-lines` (500), `large-diff-files` (20) and `timeout-minutes` per tier (45). Draft PRs, fork PRs, bot PRs and PRs from untrusted authors get no review, and the job log says why. Test the routing with `python3 tests/test_opencode_review_workflow.py`.

### BPHS

`bphs/` holds BrightPath Human Services work skills, one folder per skill.

- **bphs-ingest-cc**: turns a Chase card workbook (Transactions + Accounts tabs) into a Chase Bank bill-import CSV for QuickBooks (Bill Numbers `CHS-#####`), one line per short-code and program 600-611.
