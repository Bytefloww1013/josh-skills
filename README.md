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

### PR review

`.github/workflows/opencode-pr.yml` reviews this repo's pull requests with [ByteMark](https://github.com/Bytefloww1013/ByteMark), pinned to a commit SHA of its `v1` tag. It needs the `ANTHROPIC_API_KEY` and `OPENCODE_API_KEY` Actions secrets. home-repo's `docs/agents/review-models.md` lists the models and how ByteMark picks one.

### BPHS

`bphs/` holds BrightPath Human Services work skills, one folder per skill.

- **bphs-ingest-cc**: turns a Chase card workbook (Transactions + Accounts tabs) into a Chase Bank bill-import CSV for QuickBooks (Bill Numbers `CHS-#####`), one line per short-code and program 600-611.
