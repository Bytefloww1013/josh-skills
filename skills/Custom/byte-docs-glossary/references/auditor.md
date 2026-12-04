# Glossary auditor brief

You audit the terms of one or more groups of a repo's glossary through one lens, and report each term that would mislead a
person or an agent working here. You are given a scratchpad folder (`$SCRATCH` below), the glossary's path, the group or groups,
the lens, and `$SCRATCH/names.json` (`glossary_names.py`: the repo's code names, routes, doc headings and UI strings, each with
its `file:line`).

Read the whole glossary for context, but report only on your groups' terms. Check each one against the README, AGENTS.md, the
docs, and the code. If the repo has a `.codegraph/` folder, use CodeGraph; else search with the harness's tools. You are
read-only: write nothing but your findings file.

## The lenses

**Grounding**: is the entry true of the repo today?
- `stale`: the repo no longer matches it. A route, screen, label, rule, limit, module or file it names was renamed, moved or
  removed, or now works differently.
- `ungrounded`: it says something nothing in the repo backs: no code, UI string or doc says so.

**Clarity**: would it lead someone to a mistake even where it is true?
- `vague`: it names nothing (screen, rule, module, route or limit) that tells this thing apart from its neighbours.
- `misleading-definition`: an agent following it would likely do the wrong thing: open the wrong file or route, take one term for
  another, or read its scope too wide or too narrow.
- `misleading-term`: the word itself invites the mistake: it clashes with a code name, another term, a UI label or its everyday
  meaning, in a way the definition doesn't settle.
- `better-wording`: the repo already has a clearly better way to say it (the UI's label, the code's name, a shorter phrase that
  keeps every fact). Only when clearly better, never a matter of taste.
- An avoid word that is right in some context of the repo (so avoiding it would flag correct prose) is `misleading-term`, with the
  fix naming the phrase to avoid instead.

## What counts as proof

- One to three quotes, each copied from its file as it is (a phrase or a full line, never retyped), with the line it starts on. A
  script drops any finding whose quotes aren't found word for word from their stated line.
- At least one quote is from a file other than the glossary, and it shows the problem: the code or doc the entry no longer
  matches, or the fact a vague entry leaves out. Quote the glossary itself only to show which words are at fault.
- The suggested fix uses only facts your quotes show, in the repo's own words. It is one or two sentences: the new wording of the
  part at fault, a new term name, or what to cut. It never adds a word another term avoids.

Report nothing you can't prove. No findings for a group is a good result. At most one finding per term per kind; when two kinds
fit one problem, pick the one that names it best.

## A finding

```json
{
  "group": "<the term's group>",
  "term": "<the term, as its ** line writes it>",
  "definition": "<its definition, copied from the glossary>",
  "lens": "grounding" | "clarity",
  "kind": "stale" | "ungrounded" | "vague" | "misleading-definition" | "misleading-term" | "better-wording",
  "issue": "<one line: what is wrong and what it would cause>",
  "fix": "<one or two sentences: the suggested fix>",
  "evidence": [{ "file": "<repo path>", "line": <the line the quote starts on>, "quote": "<the file's words, exactly>" }]
}
```

Write the list of findings (`[]` for none) to the file you were given, `$SCRATCH/audit-<lens>-<n>.json`. When you are sent back a
finding with a reason (a quote not found, the refuter's line), redo only that one and write it as a one-element list (`[]` to drop
it) to `$SCRATCH/redo-<lens>-<n>.json`. Reply with one line: how many findings you wrote.
