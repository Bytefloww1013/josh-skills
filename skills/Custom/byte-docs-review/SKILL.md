---
name: byte-docs-review
description: Review a repo's docs against the code they describe, through a finder, a word-for-word quote check and an independent refuter, and report only the drift that survives, as a PR comment (pr), a docs-drift issue (full) or here (--no-post). Use before merging a PR that changes code a doc describes, or for a periodic full docs audit.
argument-hint: "pr [<PR number>] | full [<folder>] [--base <ref>] [--no-post]"
---

# byte-docs-review

Arguments: $ARGUMENTS

In a harness that does not fill in `$ARGUMENTS` (Codex, Antigravity), take the arguments from the user's request.

Run this only with the user's permission, since it can post a PR comment (`pr`) or open an issue (`full`). Implied permission is
enough when evidence or precedent supports it, such as the user asking for a docs review of this PR. Say in the reply which it
was. With `--no-post` it posts nothing, whatever the permission.

## Working in any repo and any harness

- `<skill-dir>` is the folder that holds this file. Run its scripts from inside the target repo as
  `python3 -I <skill-dir>/scripts/<script>.py`; `--help` on each gives its contract.
- `$SCRATCH` is the session's scratchpad when the harness names one, else a new folder from `mktemp -d`. Every bundle, finding
  and draft goes there, never into the repo.
- **The repo's rules.** Read, when they exist:
  - `.byte-stack/references/byte-docs-review/criteria.md`, the repo's own review criteria;
  - the files the bundle lists under `conventions` (its writing directive, docs README, AGENTS.md, CLAUDE.md).
  - The docs are held to those rules. This skill adds only the evidence rules below.
- **A subagent** gets a brief file from `references/` and the inputs the step names, nothing else: never this conversation and
  never another agent's reasoning.
  - How to start one: in Claude Code, the Agent tool (a general-purpose agent); in Codex, spawn an agent; in Antigravity, its
    subagent.
  - If the repo names a model for a role (for example `docs/agents/sub-agent-choice.md`), use it.
  - With no subagents, run the pass yourself, reading only those inputs, and say in the report that the pass was not
    independent.

## Step 1 - Read the arguments

- `pr [<PR number>]`: the docs a PR touches. With no number, the current branch's PR (`gh pr view`); if the branch has none, use
  `--base` instead (default `origin/main`).
- `full [<folder>]`: every doc, or only those under one folder (`full docs/how-to`).
- `--base <ref>`: compare with this ref instead of a PR's base, when there is no PR yet.
- `--no-post`: print the report here; post nothing.

Anything else: stop and show the argument hint.

## Step 2 - The repo's own checks first

Find the doc and lint checks the repo documents (AGENTS.md, CLAUDE.md, a `SCRIPTS.md`, a verify script or CI workflow) and run
them, stopping at the first that fails. Report a failure as its own output: a finding a script can make is never left to an
agent. If the repo has no doc checks, say so and go on.

## Step 3 - Build the bundle

- `pr`: `python3 -I <skill-dir>/scripts/review_bundle.py --pr <n> > $SCRATCH/bundle.json`, or `--base <ref>` with no PR.
- `full`: `python3 -I <skill-dir>/scripts/review_bundle.py --all [--folder <folder>] > $SCRATCH/bundle.json`.

The bundle reads the docs from the working tree, so for another branch's PR check that branch out first (`gh pr checkout <n>`).
If it lists no docs, say so and stop: there is nothing to review. Leave out a generated doc the repo's checks already own with
`--exclude <glob>`.

## Step 4 - The finder

Start one finder subagent with `references/finder.md`, the bundle's path and `$SCRATCH`. For a bundle of more than about 25
docs, split the docs between two or three finders by folder, never giving two of them the same doc. Each writes
`$SCRATCH/findings-<n>.json`. Merge them:

```bash
python3 -c 'import json,sys; print(json.dumps([f for p in sys.argv[1:] for f in json.load(open(p))], indent=2))' $SCRATCH/findings-*.json > $SCRATCH/findings.json
```

## Step 5 - The quote check

```bash
python3 -I <skill-dir>/scripts/quote_check.py $SCRATCH/findings.json > $SCRATCH/quoted.json
```

Keep its stderr: how many it kept, and each dropped item's index and reason.

## Step 6 - The refuter

Start one fresh refuter subagent with `references/refuter.md` and, for each finding the quote check kept, only its `doc` and
`code` quotes and locations, numbered from 0. Never pass the finder's `why`. It answers `upheld` or `refuted` per finding, with
evidence. Keep the upheld ones, with the finder's `why`, in `$SCRATCH/upheld.json`.

## Step 7 - Report

The summary line, filled from the steps above (`n/a` where a number isn't known):

```text
byte-docs-review: <docs> docs reviewed, <raised> findings raised, <quote> dropped by the quote check, <refuted> dropped by the refuter, <upheld> upheld
```

The post is the summary line, a table of the findings (doc `file:line`, code `file:line`, why, cause), a line saying whether the
refuter was an independent subagent, then the marker and the findings as JSON, so a later tool can read them:

````markdown
<!-- byte-docs-review:findings -->
```json
{ "summary": "<the summary line>", "findings": [ ... ] }
```
````

- `pr`: `gh pr comment <n> --body-file $SCRATCH/post.md`.
- `full`: `gh issue create --title "Docs drift: full review <YYYY-MM-DD>" --body-file $SCRATCH/post.md`, with
  `--label docs-drift` when the repo has that label (`gh label list`). Use the repo's issue tracker if AGENTS.md names another.
- `--no-post`, or no findings left: print the post here instead. A `full` review with no findings opens no issue.

Then tell the user the summary line and where it went. Fix nothing unless the user asks: the findings are theirs to act on.

## Gotchas

- The quote check needs exact text. Finders copy quotes from the bundle's numbered text (without the number and tab) and from
  the code files, never from memory.
- The refuter must not see the finder's reasoning, or it stops being a second opinion.
- In a repo whose docs carry no `sources` header, a doc's sources are the repo files its text names in backticks or links. A doc
  that names no file gets only a read for internal consistency and the repo's rules.
- Keep the marker and JSON exactly as above, so a later report can read every post.
