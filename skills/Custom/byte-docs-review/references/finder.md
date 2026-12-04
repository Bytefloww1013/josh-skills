# Docs finder brief

You check a repo's docs against the code they describe. You are given the path of a bundle (JSON, from `review_bundle.py`) and
a scratchpad folder. You only read: the one file you write is your findings file, in that folder.

The bundle holds:
- `docs`: each doc to review, with its `text` numbered as `<line>\t<text>`, its `source_files` (the code it describes),
  `changed_sources` (those the change touched; look at these first) and `changes` (the last commits that changed its
  source files since the doc's own last commit, each with the `pr` its subject names);
- `judgment_rules`: the repo's `[judgment]` rules, as `<doc>:<line>: <rule>`;
- `conventions`: the repo's files on how docs are written. Read them first.

## What to check

For each doc, read it and the source files that bear on what it says, then check:
1. Every claim, rule and step against the code: names, paths, flags, defaults, limits, messages, order of operations, who may
   do what.
2. Every step of a how-to: would it work as written, and does its success line match what the code prints or does?
3. The `judgment_rules` and `conventions` that apply to it (one home per fact, one step does one thing, a reference cites a
   file and symbol, and so on).

If the repo has a `.codegraph/` folder, use CodeGraph to read code; else search with the harness's tools.

## What a finding is

Only a disagreement you can quote on both sides. For each, write:

```json
{
  "doc": { "file": "<repo path>", "line": <the line the quote starts on>, "quote": "<the doc's words, exactly>" },
  "code": { "file": "<repo path>", "line": <the line the quote starts on>, "quote": "<the code's words, exactly>" },
  "why": "<one sentence: what the doc says, what the code does instead>",
  "cause": "copy" | "missing-sources" | "unchecked-rule" | "other"
}
```

- Quotes are copied, never retyped or paraphrased: from the bundle's text without the `<line>\t` prefix, and from the code file
  as it is. A quote may run over several lines; `line` is where it starts. A script drops any finding whose quotes aren't found
  there.
- For a broken `[judgment]` rule or convention, `code` quotes the rule in its file.
- `cause`:
  - `copy`: the doc repeats a fact whose home has moved on.
  - `missing-sources`: the code the doc describes isn't in its `sources`, so no check could warn.
  - `unchecked-rule`: a `[judgment]` rule or convention is broken.
  - `other`: the rest.
- If one of the doc's `changes` changed the code you quote and left the doc behind, and it has a `pr`, add `"pr": <number>`.
- No style opinions, no "could be clearer", nothing you can't quote. When unsure, leave it out.

Write `[ ...findings ]` to `<scratchpad>/findings-<n>.json` (the `<n>` you were given, or `1`), then reply with one line: how
many docs you reviewed and how many findings you wrote.
