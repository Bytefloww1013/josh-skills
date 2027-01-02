---
name: gen-issue
description: "File, open, create, or make a GitHub issue or ticket with gh. Use when the user asks for one, or to turn a request into an issue with requirements and labels."
disable-model-invocation: false
argument-hint: "[--grill] <what the issue is about>"
---

# /byte-stack:gen-issue

Request: $ARGUMENTS

It posts to GitHub, so run it when the user asks for an issue or a skill or playbook the user started calls for one; otherwise ask the user first.

If the request starts with `--grill`, strip the flag and run Step 1b after Step 1; without it, skip Step 1b.

## Step 1 - Preflight

Run these from the current directory. Stop and tell the user if any fails; never log in or change gh config for them.
- `gh auth status` - uses the credentials already in gh
- `gh repo view --json nameWithOwner,url` - must be inside a GitHub repo
- `gh label list --limit 200 --json name,description` - the only labels you may use

If the request is too vague to fill Why and Requirements, ask one short question first. Read relevant code or docs in the repo only when it makes the issue more accurate.

## Step 1b - Grill (`--grill` only)

Grill the user until the request is one narrow issue: a single problem, a clear in/out scope, the area of the code it touches, and an observable Definition of Done. The step is complete when every section of Step 3's body can be written from the user's answers alone, with no guess left.

1. Read the code, docs and ADRs the request touches (`codegraph_explore` where `.codegraph/` exists). Write the open questions: one decision each, broadest first (what problem, then scope, then area, then behaviour, then done). Then repeat steps 2-5 for each open question, one question at a time, and finish one question before you start the next.
2. Locate bmode as Step 5 says. Make a run folder outside the repo for `RUN_DIR`. Fill bmode's decider brief with `sh "<bmode directory>/bin/launch.sh" byte-stack fill-brief gen-issue-decider` (`fill-brief --keys gen-issue-decider` lists the values) and give it to a fresh delegate. Use the host default unless an applicable policy specifies a target. Save the report from its reply, without a code fence around it, to `<RUN_DIR>/decider-report.md` and run `sh "<bmode directory>/bin/launch.sh" byte-stack check-report gen-issue-decider "<RUN_DIR>/decider-report.md"`. Use the report in step 3 only when the check exits 0. On exit 1, send the reported problems back to the delegate once, save the new report and check it again. On exit 2, correct the path or the command and run it again. If the second report fails too, drop it. Then, or without bmode or delegation, answer the question yourself, back each answer with a `path:line` and its quoted line, and take your own answers through step 3 too.
3. Open each cited `path:line` and keep only the proof that says what the independent reader claims.
4. Ask the question in chat: the question, then the answers as a numbered list, the recommended one first with `(Recommended)` and its proof. The user picks a number or writes their own answer. End the turn and wait.
5. Accept the answer, or push back with the proof. Each question gets at most two pushbacks:
   - First: the answer conflicts with the code, a doc or the architecture.
   - Second: only for a **one-way door**: the answer risks irreversible harm (data loss, production), changes the architecture (module boundaries, storage or a public interface). Name which.
   - After that, or when the user holds their answer, the user's answer is final. Record any accepted irreversible consequence in the issue.
6. When no question is open, post the interpretation in 2-4 lines and go on to Step 2 when the user says yes.

## Step 2 - Title

`[TYPE] <Action> <specific what and where>`

Use the target repository’s title or branch conventions when specified. The following defaults fit issue-based branches:

- TYPE, in brackets and all caps, one of: FEATURE (new behaviour), BUG (something broken, including a performance or security fault), REFACTOR (same behaviour, better code), DOC (docs only), CHORE (tooling, dependencies, upkeep), TEST (tests only), CI (pipelines). Research or a spike takes the type of the change it is for.
- Starts with one of these verbs: Add, Build, Change, Delete, Fix, Install, Move, Remove, Rename, Update, Upgrade
- Descriptive, under ~80 characters, no trailing period
- Example: `[FEATURE] Build an in-repo docs context system to stop docs drift` (branch `feature/build-issue30-docs-context-system`)

## Step 3 - Body

Markdown, in this order, written with technical-writing and then unslop. Concise: enough to work from, nothing padded. Skip filler like "This issue is about...".

```markdown
## Why
<1-3 sentences: the problem or value, who it affects>

## Requirements
- <must-have behavior or constraint>

## Changes
- <area / file / component> - <what changes>

## General Steps
- [ ] <step>
- [ ] <step>
- [ ] <step>

## Definition of Done
- <observable outcome that proves the issue is complete>

## References
- [<title>](<url>)
```

- General Steps: 3-6 high-level checkboxes, not a full plan
- Definition of Done: what is true once this is finished (behavior, tests passing, docs updated), not a visual description
- References: real links only (docs, related issues/PRs, repo files via the repo URL, pages on the site). Never invent URLs; if there are none, write `- None yet`

## Step 4 - Labels

Use a reversibility label when the target tracker defines one. Otherwise use its existing triage conventions.

Add any other labels from Step 1 that clearly fit (type, area, priority). Never create labels.

## Step 5 - Create

Locate the installed `bmode` skill directory (sibling `../bmode` in a full plugin install). If `bmode` is unavailable in a selective install, report that `bmode` is required to check the claims, give the user the drafted title and body, and stop without creating the issue.

Write the body to a temp file outside the repo. Beside it, write `<temp file>.claims` with one claim per checkable fact in the title and body: each URL, `#N`, advisory id, version, commit SHA and `path:line`, and each cited `path:line` as a `QUOTE` line with its quoted text (the independent reader's proof when Step 1b ran). The format and examples are in bmode's `references/claims.md`; find it with `sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve references claims.md`. From the target checkout, run:

```
sh "<bmode directory>/bin/launch.sh" byte-stack check-claims --title "<title>" <temp file>
```

Fix the body or the claims until it prints PASS. A `JUDGEMENT` line needs a claims refuter first (see `claims.md`). Then:

```
gh issue create --title "<title>" --body-file <temp file> [--label "<a>" --label "<b>"]
```

In Claude Code the byte-stack claims gate runs the same check again and refuses the post if it fails. Delete the temp file and its claims file. Reply with the issue URL and the title only.
