---
name: byte-docs-add
description: Add a doc to a repo's docs - a how-to, directive or reference, or the doc for a skill - in the folder and shape the repo uses, after checking the repo doesn't already cover it. Use when a procedure, rule, fact or skill has no doc yet.
argument-hint: "how-to <topic> | directive <topic> | reference <topic> | skill <name> [--repo <owner/name>] [--install \"<command>\"]"
---

# byte-docs-add

Arguments: $ARGUMENTS

In a harness that does not fill in `$ARGUMENTS` (Codex, Antigravity), take the arguments from the user's request.

Run this only with the user's permission, since it adds a doc to the repo. Implied permission is enough when evidence or
precedent supports it, such as the user asking for this doc, or for the skill, rule or procedure it documents. Say in the reply
which it was.

## Working in any repo and any harness

- `<skill-dir>` is the folder that holds this file. Run its scripts from inside the target repo as
  `python3 -I <skill-dir>/scripts/<script>.py`; `--help` on each gives its contract.
- `$SCRATCH` is the session's scratchpad when the harness names one, else a new folder from `mktemp -d`. The draft goes there
  until it passes Step 2.
- **The repo's rules come first.** Read, when they exist:
  - `.byte-stack/references/byte-docs-add/criteria.md`;
  - the repo's writing directive (often `docs/directives/writing-docs.md`);
  - its docs index (often `docs/README.md`), and AGENTS.md or CLAUDE.md.
  - They decide the folder, the header and the shape of each type. This skill holds only the defaults below, for a repo that
    says nothing.
- **Asking the user**: with the harness's question tool (AskUserQuestion in Claude Code), else as a numbered question in chat.
  Then wait.

## Step 1 - Read the arguments

| Type | Default folder | It holds |
| --- | --- | --- |
| `how-to <topic>` | `docs/how-to/` | numbered steps, each with what success looks like, and `## Guidance` |
| `directive <topic>` | `docs/directives/` | `## Rules`, each ending in `[enforced: <path>]` or `[judgment]`, and `## Guidance` |
| `reference <topic>` | `docs/references/` | facts and one-way-door decisions, each backed by a file and a symbol |
| `skill <name>` | `docs/skills/` | the five sections in Step 3, for a skill installed in or written for this repo |

`--repo <owner/name>` and `--install "<command>"` go with `skill` only. Anything else: stop and show the argument hint.

Where the repo keeps a type is the repo's call: use the folder its docs index or directive names for it. A decision record goes
in `docs/adr/` through the repo's own ADR process, not here.

## Step 2 - Is it needed?

1. Read the docs index and the docs already in the type's folder.
2. Search the docs and steering files for the topic's key words.
3. Draft the doc in `$SCRATCH/<name>.md`, then compare it with the docs:

   ```bash
   python3 -I <skill-dir>/scripts/overlap_check.py $SCRATCH/<name>.md
   ```

   A command the draft shares with another doc, or a near-identical sentence, means that fact already has a home.

Stop, say why with `file:line` examples, and wait for the user to confirm before going on, when:
- the repo already covers it (link to that home instead, or add to that doc);
- it isn't needed (one sentence in an existing doc would do);
- it doesn't fit the type (a rule written as steps, a procedure written as facts);
- the type's folder doesn't exist yet. A new folder changes the docs system itself, so propose it, and the index entry it needs,
  as a change of its own.

## Step 3 - Write it

1. Put it at `<folder>/<name>.md`, a short lower-case name joined with `-`.
2. If the repo's docs start with a front-matter header, start it the same way. A common one holds `description` (one line on
   what it is for), `sources` (the files it describes; never empty) and `enforced-by` (a directive: the union of its rule tags;
   any other doc: the checks that enforce it, or `[]`). If the repo's docs have no header, add none.
3. By type:
   - `how-to`: a first paragraph of 40 words or fewer, then numbered steps. One step does one thing. A step that can't be undone
     gets a `**Stop:**` line asking for the operator's go-ahead. Each step ends with what success looks like ("Expect …").
   - `directive`: each rule tagged `[enforced: <path>]` (a script that checks it) or `[judgment]`. Advice that is neither goes
     under `## Guidance`.
   - `reference`: refuse any claim you can't back with a file and a symbol (never a line number). Leave it out and tell the user.
   - `skill`: these `##` sections, in order:
     - **What it does and when it's used**
     - **Install**: for a skill pinned in `skills-lock.json`,
       `npx skills add <source> --skill <name> -a claude-code -a codex -a antigravity --copy` with its `source` there (or
       `--repo`); `--install` replaces the whole line. For a skill written in this repo: "In this repo, no install."
     - **Run**: how to start it (`/<name> …` in Claude Code, `$<name> …` in Codex, the skill's name in Antigravity) and what it
       needs (tools, logins).
     - **Arguments**: every argument in the skill's `argument-hint`, each with what it does and an example. "None" if it has no
       hint.
     - **Gotchas**
   - Check every command and example against the real interface (`--help`, the script, the skill's `SKILL.md`) before writing it.
4. Add the doc to the repo's index the way the repo does it (its generator, or the list in its docs README). Then run the repo's
   own doc checks, from AGENTS.md, `SCRIPTS.md` or its verify script, and fix what they report.

Then show the user the new doc's path and what it covers. Commit only when the user asks.

## Gotchas

- A new doc of a type the repo already has is an ordinary change. A new type or folder changes the docs system itself, which
  goes in a change of its own.
- A module's own rules go in its own `README.md`, not in `docs/`.
- One home per fact: when the draft repeats a command or rule, link to its home instead of copying it.
