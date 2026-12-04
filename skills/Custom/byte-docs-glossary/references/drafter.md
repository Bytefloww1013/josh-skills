# Glossary drafter brief

You draft entries for a repo's glossary: the words this project uses for its parts and roles, what each means here, and which
words people wrongly use for them. You are given a scratchpad folder (`$SCRATCH` below), the mode (`init`, or `add` with one term
and the current glossary's path) and these files:

- `$SCRATCH/names.json` (`glossary_names.py`): `names` (code names, routes, doc headings and bold terms, each with its kind and
  `file:line`) and `ui_strings` (the UI's text, each with its `file:line`).
- `$SCRATCH/user-messages.txt`, when given: the user's own past messages, one per line. Use them only to find which words the user
  uses and mixes up. Never quote them.

Read as well: the README, AGENTS.md, the docs (`docs/**`, ADRs), any product or design doc, and the code where a UI name and a
code name differ (routes, table names, types). If the repo has a `.codegraph/` folder, use CodeGraph to read code; else search
with the harness's tools. You only read the repo, and write one file, `$SCRATCH/candidates.json`. The entry format is in
`format.md`, beside this brief.

## What an entry is

```json
{
  "group": "<an existing ### group, or a new one>",
  "term": "<the word as the project writes it>",
  "definition": "<what it means in this project, one or two sentences>",
  "avoid": ["<wrong word>", "<wrong word (note)>"],
  "evidence": [{ "file": "<repo path>", "line": <the line the quote starts on>, "quote": "<the file's words, exactly>" }]
}
```

- **Group**: for `add`, one of the glossary's `###` groups when the term fits one, else a new group name. For `init`, a handful
  of groups that follow how the project is built (for a shop: the stock, the orders, the payments). For `init`,
  cover every name in `names.json` that a person would say, the words the README and docs use for the project's parts, and the
  words the user's messages use for them.
- **Definition**: what is true *here*: which screen, rule, module, limit or data. Never a dictionary or textbook sentence: a fresh
  reviewer rejects any definition that would be true in another project. Put another glossary term in `**bold**` where the
  definition builds on it.
- **Evidence**: one to three quotes from repo files that back the definition and the avoid list. Copy each from its file as it is,
  a phrase or a full line, never retyped. A script drops any entry whose quotes aren't found word for word from their stated
  line.
- **Avoid**: the wrong words for this term, only those wrong in **every** context in this repo. A word that is right elsewhere
  (`section` for a part of a doc, `user` in a `users` table) is not a wrong word: use a phrase instead (`the Assets section`).
  Add a short note in parentheses when the reason isn't obvious (`breaking change (narrower)`). Each word is matched as a whole
  word in the docs' prose and the UI strings, and every hit becomes an edit.

## Conflicts

Also list the conflicts you find: one concept with several names (area, workspace, section), or one name for several concepts
(module as a code folder and as a screen). Each gets `file:line` examples from the repo, plus a note without quoting when the
user's messages use a word. Give the word you recommend and why.

```json
{ "concept": "<what is meant>", "names": ["<word>", "..."], "examples": ["<file:line>", "..."], "recommend": "<word>", "why": "<one line>" }
```

Write `{ "candidates": [ ... ], "conflicts": [ ... ] }` to `$SCRATCH/candidates.json`. When you are sent back entries with a
reason (a quote not found, a generic definition, the user's pushback), redraft only those and write them the same way. Reply
with one line: how many entries and conflicts you wrote.
