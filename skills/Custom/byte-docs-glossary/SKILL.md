---
name: byte-docs-glossary
description: Build, grow or audit a repo's GLOSSARY.md (the domain glossary of terms, definitions and words to avoid) from quotes in the repo, with a word-for-word quote check and an independent refuter, writing nothing until the user says so. Use when a new project word needs an entry, terms get mixed up, or the user asks for a glossary audit.
argument-hint: "init [--no-transcripts] | add <term> [--no-transcripts] | audit"
---

# byte-docs-glossary

Arguments: $ARGUMENTS

In a harness that does not fill in `$ARGUMENTS` (Codex, Antigravity), take the arguments from the user's request.

Run this only with the user's permission, since it can end in glossary writes. Implied permission is enough when evidence or
precedent supports it, such as the user asking for this term or this audit. A term the glossary doesn't have yet needs the
user's yes to that term. Say in the reply which it was. Permission to run answers no gate below: Step 7's **Write it** and A6's
rows stay the user's.

## Working in any repo and any harness

- `<skill-dir>` is the folder that holds this file. Run its scripts from inside the target repo as
  `python3 -I <skill-dir>/scripts/<script>.py`; `--help` on each gives its contract.
- `$SCRATCH` is the session's scratchpad when the harness names one, else a new folder from `mktemp -d`. Every harvest and draft
  goes there, never into the repo, until the user picks **Write it**.
- **Which glossary.** It is `GLOSSARY.md` at the repo root, unless `GLOSSARY-MAP.md` exists there: then the map points at one
  `GLOSSARY.md` per context. Pick the context the term or the user names, and ask when it is unclear. `$GLOSSARY` below is the
  chosen file.
- **The format** is in `references/format.md`. `glossary_check.py` holds every draft to it.
- **The repo's rules.** Read `.byte-stack/references/byte-docs-glossary/criteria.md` when it exists, and the repo's writing
  directive and AGENTS.md. Its rules on glossary words apply on top of this skill's.
- **A subagent** gets a brief file from `references/` and the inputs the step names, nothing else: never this conversation and
  never another agent's reasoning.
  - How to start one: in Claude Code, the Agent tool (a general-purpose agent); in Codex, spawn an agent; in Antigravity, its
    subagent.
  - If the repo names a model for a role (for example `docs/agents/sub-agent-choice.md`), use it.
  - With no subagents, do the pass yourself, reading only those inputs, and tell the user the check was not independent.
- **Asking the user**: with the harness's question tool (AskUserQuestion in Claude Code), at most 4 questions a round, the
  recommended option first; else as numbered questions in chat. Then wait.

## Step 1 - Read the arguments

- `init`: build the whole glossary. If `$GLOSSARY` exists, stop and point to `add <term>`.
- `add <term>`: draft one term and put it in its group. If there is no glossary yet, stop and point to `init`. If the term is
  already there, show its entry and ask whether to redraft it; if not, stop.
- `audit`: check every term for problems and suggest fixes, writing nothing until the user approves one. If there is no glossary
  yet, stop and point to `init`. It takes no other argument. Go to **Audit** below; Steps 2-8 run only for the fixes it approves.
- `--no-transcripts`: leave the user's past messages out of the harvest.

Anything else: stop and show the argument hint.

## Step 2 - Harvest

```bash
python3 -I <skill-dir>/scripts/glossary_names.py > $SCRATCH/names.json
```

Unless `--no-transcripts`, collect the user's own typed messages from past Claude Code and Codex sessions in this repo:

```bash
python3 -I <skill-dir>/scripts/user_messages.py > $SCRATCH/user-messages.txt
```

The script can't read Antigravity's conversation store, so under Antigravity say that its sessions were left out. The messages
are only for finding candidate terms and the words the user mixes up. Nothing from them is quoted in the repo, and every claim
cites repo files.

## Step 3 - The drafter

Start one drafter subagent with `references/drafter.md`, `$SCRATCH`, the mode (`init`, or `add` with the term and `$GLOSSARY`'s
path), and the harvest files' paths. It writes `$SCRATCH/candidates.json`: a `candidates` list (group, term, definition, avoid,
evidence quotes) and a `conflicts` list.

## Step 4 - The quote check

```bash
python3 -I <skill-dir>/scripts/quote_check.py $SCRATCH/candidates.json > $SCRATCH/quoted.json
```

Keep its stderr: how many it kept, and each dropped candidate's index and reason. A dropped candidate goes back to the drafter
once with that reason; if its quotes still fail, it is left out, and the user is told.

## Step 5 - The textbook check

Start one fresh textbook-check subagent with `references/textbook-refuter.md` and, for each kept candidate, only its term and
definition, numbered from 0. Never pass the evidence, the avoid list, the drafter's reasoning or this conversation. Each `generic`
entry goes back to the drafter once with the refuter's line; if the refuter still finds it generic, it is left out.

## Step 6 - Render

Write the survivors to `$SCRATCH/GLOSSARY.md` in the format of `references/format.md`.

- For `init`: the project's name as the title, an intro of at most two sentences, `## Language`, then the groups and their terms.
  Order the groups from the user's view of the project inward, and order the terms within a group so each builds on the ones
  before.
- For `add`: copy `$GLOSSARY` and put the term at the end of its group, or in a new group at the end of `## Language`. Change no
  other entry.

Then check the draft:

```bash
python3 -I <skill-dir>/scripts/glossary_check.py $SCRATCH/GLOSSARY.md
python3 -I <skill-dir>/scripts/glossary_terms.py --glossary $SCRATCH/GLOSSARY.md --json > $SCRATCH/hits.json
```

Fix any shape problem before the user sees the draft. Keep the hits per avoid word for Step 7.

## Step 7 - Review with the user

Nothing goes in the repo until the user says so.

1. **Conflicts first.** Each one is a decision: one concept with several names, or one name for several concepts. Ask them, each
   with its `file:line` examples, the drafter's pick first and marked recommended, and an option to name another word.
2. **The draft.** Show `$SCRATCH/GLOSSARY.md`: send the file if the harness can, else give its path. Then list in chat one line
   per new or changed term (`Term - definition`). Show the hits per avoid word from `hits.json`:
   - a word with many doc hits means many edits, or is too broad to avoid everywhere;
   - a word with UI-string hits is held back at Step 8.
3. **Pushback.** The user pushes back in plain words on any term, definition or avoid word, or adds or drops a term. Redraft
   (send the drafter the user's words and the entries concerned), run Steps 4-6 on the changed entries, and show only those.
   Repeat as often as the user wants.
4. **The decision.** Then one question: **Write it** / **Push back more** / **Toss it**. Toss deletes the `$SCRATCH` draft and
   writes nothing.

## Step 8 - Write

1. Copy the draft to `$GLOSSARY`.
2. Run `glossary_terms.py` (no `--glossary`). For each avoid word with doc hits, list them (`file:line`) and ask whether to fix the
   docs on this branch or take the word off the `_Avoid_:` list. Change no doc wording without a yes.
3. A word with UI-string hits is fixed in the code, in a change of its own, never here. Ask whether to keep it on the list (and
   open a follow-up issue in the repo's tracker naming its UI-string hits) or take it off.
4. Run `glossary_check.py` on `$GLOSSARY` and the repo's own doc checks; all must pass.
5. Tell the user what was written and what is left (the words held back, the follow-up issues). Commit only when asked.

## Audit

`audit` changes nothing in the repo, git included (no edit, stash, checkout or commit), until the user approves rows at A6.
Every file it makes goes in `$SCRATCH`.

### A1 - Harvest

```bash
python3 -I <skill-dir>/scripts/glossary_names.py > $SCRATCH/names.json
python3 -I <skill-dir>/scripts/glossary_check.py $GLOSSARY
```

The glossary check must pass: if the glossary is out of shape, stop and report that first. The audit reads no transcripts.

### A2 - The auditors

Start one auditor subagent per lens (`grounding`, `clarity`) per group of `$GLOSSARY`, all at once, each with
`references/auditor.md`, `$SCRATCH`, the harvest file's path, `$GLOSSARY`'s path, one lens and its group's name and number. With
more than four groups, give each auditor neighbouring groups so there are at most eight. Each writes
`$SCRATCH/audit-<lens>-<n>.json`. Relaunch once an auditor whose file is missing or not a JSON list. Then merge them:

```bash
python3 -c 'import json,sys; print(json.dumps([f for p in sys.argv[1:] for f in json.load(open(p))], indent=2))' $SCRATCH/audit-*.json > $SCRATCH/findings.json
```

### A3 - The quote check

```bash
python3 -I <skill-dir>/scripts/quote_check.py $SCRATCH/findings.json > $SCRATCH/quoted.json
```

Also drop a finding whose evidence quotes only the glossary: the proof must come from the repo. A dropped finding goes back once,
with its reason, to an auditor of its lens and group; if its quotes still fail, it is left out.

### A4 - The refuter

Start one fresh audit-refuter subagent with `references/audit-refuter.md` and, for each kept finding, only its term, definition,
kind, issue, fix and evidence, numbered from 0. Never pass an auditor's reply or this conversation. With more than about 60
findings, split them between two refuters by group.

- Keep the `upheld` ones in `$SCRATCH/audit.json` and drop the `refuted` ones.
- A `fix-wrong` one goes back once, with the refuter's line, to an auditor of its lens and group. It then runs through A3 and A4
  again, with a fresh refuter shown only the redone findings. If it isn't upheld then, it is left out.

### A5 - The table

Findings on one term that describe the same problem become one row, their kinds joined. Order the rows by group, then term, and
number them. Write the summary line and the table to `$SCRATCH/audit.md`, and show both:

```text
byte-docs-glossary audit: <terms> terms, <raised> findings raised, <quote> dropped by the quote check, <refuted> dropped by the refuter, <shown> shown
```

| # | Term | Definition | Issue | Suggested fix |
| --- | --- | --- | --- | --- |
| 1 | <term> | "<the words at fault>" | **<kind>**: <issue> (`<file:line>`) | <fix> |

With no rows left, show the summary line, say the glossary has no findings, and stop.

### A6 - Permission

Ask which rows to fix: name the rows, or fix none. The user answers in plain words: rows to fix, rows to apply as written, or
another fix for a row. Fix none ends the run, with nothing written.

- **Rows to fix** (the default): send the drafter mode `add` with each row's term, `$GLOSSARY`, the harvest file and, as the
  reason to redraft, the row's finding with the approved fix and the user's words. Then Steps 4-8 for those terms.
- **Rows to apply as written**, only when the user says so: copy `$GLOSSARY` to `$SCRATCH/GLOSSARY.md`, put each fix in its place,
  and run Step 6's checks. Then Step 7 from its item 2, and Step 8.

Both kinds of row go into one draft, shown and written once.

## Gotchas

- The quote check needs exact text: the drafter and auditors copy quotes from the files, never from memory or the transcripts.
- The textbook refuter must not see the evidence: a definition copied from a quote reads as specific only if it is.
- A broad avoid word (`task`, `item`, `user`) matches ordinary prose all over the docs. Avoid only words that are wrong in
  every context of the repo, or use a phrase (`the Assets section`).
- Transcript text never lands in a tracked file, not even as an example of a misuse.
- A term in `**bold**` inside another definition is a reference to that term; keep the bold when you rename one.
