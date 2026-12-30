---
name: bmode
description: Route a repository task to a bundled or repo-local playbook and apply the relevant engineering principles.
disable-model-invocation: true
argument-hint: "[playbook key] <task>"
---

# Bmode

Read the target repository's instructions. Respect the user's scope and approval gates. Use the installed skill directory shown by your host as the base for the commands below. Run commands from the task checkout, including when the skill is installed elsewhere. In every playbook, reference and brief, `byte-stack <tool>` stands for `sh "<bmode directory>/bin/launch.sh" byte-stack <tool>`. Add `--help` to see a tool's arguments and exit codes. Every run has one baseline: before you call a task done, or rely on a delegate's report or a handoff, check the real result as `byte-stack:principle-prove-it-works` says. Playbooks don't repeat it.

## Choose and run a playbook

1. If the user supplied a key, resolve that key directly; the resolver adds a missing `.md`. Otherwise run `sh "<bmode directory>/bin/launch.sh" byte-stack assets list-playbooks` and match the task against the returned descriptions. Each line is the key, the description and the file's source (`repo` or `bundled`). When two distinct entries fit equally, give the user the choice. If none fits, say so. For a large uncovered task, use figure-it-out when available; otherwise follow the repository’s instructions. At the start of a multi-issue or multi-merge run, record the loaded state and watched rule files (`AGENTS.md`, `CLAUDE.md`, `.claude/rules/*.md`, cross-repo standards) at the run root with `sh "<bmode directory>/bin/launch.sh" byte-stack assets record --out <manifest> [--watch <file> ...]` (from another worktree, add `--project <session project dir>`). Handle its exit code and name the manifest in handoffs as `workflows/manifest-drift.md` says.
2. Run `sh "<bmode directory>/bin/launch.sh" byte-stack assets expand playbooks "<key>"`. Read the playbook at the path on the first line. Read each installed skill or principle listed on the remaining lines as needed, then follow the playbook steps. A `missing` row means only that the resolver found no file. Use the host's skill mechanism when the host lists that skill. Otherwise follow the playbook's portable step for the skill, if the playbook has one. Report the selected key and origin with the result. An investigation is read-only.
3. Resolve every named workflow, reference or optional script with `sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve <kind> "<key>"`, substituting `workflows`, `references` or `scripts` for `<kind>`. Read Markdown on demand. For scripts, inspect the resolved file and run it only as part of the authorized step. If the resolver command fails or its execution is denied, report the diagnostic and stop that lookup. Never bypass it by opening a bundled path directly. Never write a versioned plugin cache path (`plugins/cache/<marketplace>/<plugin>/<version>/`) into a brief, helper script, or file-writing command; `byte-stack assets` is the only source of bmode asset paths. For an unknown explicit key list available playbooks or the files of that kind. Optional assets may be absent.
4. Follow any playbook request for a helper using the host's skill mechanism or by reading the installed helper's SKILL.md. If an optional helper is unavailable, carry out its portable step directly and disclose the limitation. Refer to the target checkout's rules for checks, issue tracking, branches, external actions and production work. Never open a PR or merge without the user's authorization. Right before any merge, after every review fix and wait, run the merge gate: `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>] [--scan <run dir>] [--project <session project dir>]`. Resolve and follow `workflows/merge-gate.md` for its exit codes, what to do with each finding, and the pinned merge. Merge only on exit 0, and only the head commit it prints. At each issue boundary in a multi-issue run, run `sh "<bmode directory>/bin/launch.sh" byte-stack assets check [--manifest <manifest>] [--scan <run dir>]`. Continue only on exit 0. Otherwise stop before the next issue and follow `workflows/manifest-drift.md`.

## Principles

Apply the relevant principle skills when their triggers match. Read each available principle's SKILL.md before citing it. The principle name and trigger remain usable in a selective bmode install.

| Area | Principle | Skill | Trigger |
| --- | --- | --- | --- |
| Core | Laziness Protocol | `byte-stack:principle-laziness-protocol` | Apply when refactoring, evaluating diff size, or tempted to add abstractions, layers, or signal threading. |
| Core | Foundational Thinking | `byte-stack:principle-foundational-thinking` | Apply before writing logic: choosing core types and data structures, sequencing scaffold-vs-feature work, asking what concurrent actors share. |
| Core | Redesign from First Principles | `byte-stack:principle-redesign-from-first-principles` | Apply when integrating a new requirement into an existing design. |
| Core | Attack the Premise | `byte-stack:principle-attack-the-premise` | Apply when two or more fixes that share one premise have failed the same gate. |
| Core | Subtract Before You Add | `byte-stack:principle-subtract-before-you-add` | Apply when sequencing an addition, refactor, or rewrite. |
| Core | Minimize Reader Load | `byte-stack:principle-minimize-reader-load` | Apply when reviewing or shaping code that's hard to trace. |
| Core | Outcome-Oriented Execution | `byte-stack:principle-outcome-oriented-execution` | Apply during planned rewrites and migrations with explicit phase boundaries. |
| Core | Experience First | `byte-stack:principle-experience-first` | Apply when product, UX, or feature-scope tradeoffs come up, including the shape of an API another module calls. |
| Core | Exhaust the Design Space | `byte-stack:principle-exhaust-the-design-space` | Apply when facing a novel UI interaction or architectural decision with no precedent in the codebase. |
| Core | Build the Lever | `byte-stack:principle-build-the-lever` | Apply to any non-trivial work, not just bulk work: edits, migrations, analyses, checks. |
| Architecture | Model the Domain | `byte-stack:principle-model-the-domain` | Apply when writing stateful logic, or when code branches a lot or repeats a shape assumption across files. |
| Architecture | Boundary Discipline | `byte-stack:principle-boundary-discipline` | Apply when wiring validation, error handling, or framework adapters. |
| Architecture | Type System Discipline | `byte-stack:principle-type-system-discipline` | Apply when designing types, reviewing a function signature, or writing code in any statically-typed language. |
| Architecture | Make Operations Idempotent | `byte-stack:principle-make-operations-idempotent` | Apply when designing commands, lifecycle steps, or processing loops that run amid crashes, restarts, and retries. |
| Architecture | Migrate Callers Then Delete Legacy APIs | `byte-stack:principle-migrate-callers-then-delete-legacy-apis` | Apply when introducing a new internal API while old callers still exist. |
| Architecture | Separate Before Serializing Shared State | `byte-stack:principle-separate-before-serializing-shared-state` | Apply when concurrent actors might write to the same file, branch, key, or state object. |
| Verification | Prove It Works | `byte-stack:principle-prove-it-works` | Apply after completing a task, before declaring done, and before relying on a subagent's report or a handoff's claim. |
| Verification | Fix Root Causes | `byte-stack:principle-fix-root-causes` | Apply when debugging. |
| Verification | Sequence Work into Verifiable Units | `byte-stack:principle-sequence-verifiable-units` | Apply to multi-step work (sweeps, migrations, runs of similar edits) and to how you stack commits and PRs. |
| Verification | Test Behavior, Not Implementation | `byte-stack:principle-test-behavior-not-implementation` | Apply when you write, change, or keep a test. |
| Verification | Explain the Number | `byte-stack:principle-explain-the-number` | Apply before you measure, and before you trust, report, or act on a number you measured: a speedup, a regression, a throughput, a latency, or an eval result. |
| Delegation | Guard the Context Window | `byte-stack:principle-guard-the-context-window` | Apply before or while context fills: large outputs, long files, repeated reads, multi-file reads, codebase searches, doc lookups, long research, or fan-out planning. |
| Delegation | Never Block on the Human | `byte-stack:principle-never-block-on-the-human` | Apply when tempted to ask 'should I do X?' on reversible work that no approval gate covers. |
| Meta | Encode Lessons in Structure | `byte-stack:principle-encode-lessons-in-structure` | Apply when you catch yourself writing the same instruction a second time, or notice a recurring correction. |

## Helpers

For a subsystem or ownership question, use `how`. For effects on callers, use `blast-radius`. Use `architect` when the implementation hinges on an unresolved design choice. Use `docs-add` for a new procedure or reference and `docs-review` to check claims against code. When you delegate its finder or refuter, resolve `references/briefs/docs-review-finder.md` or `references/briefs/docs-review-refuter.md`. Use `gen-issue` to file a GitHub issue. Resolve `references/briefs/gen-issue-decider.md` for its `--grill` decider brief. Use `in-your-own-words` before planning a large, vague or ambiguous request while a user can answer it, and wait for the correction. Write every Markdown file (docs, plans, READMEs, skill docs), issue and PR body and commit message with `technical-writing`, then run `unslop` on the result. Run `unslop` on all prose a user of the product may see, such as UI text, CLI output, error messages, emails and help text, and on any other prose a reader gets, such as a report or an answer. Use `figure-it-out` to design an uncovered multi-part workflow. Use `capture-playbook` to save a proven repo workflow into `.byte-stack/`. `extract-assets` is a separate maintenance command that only the user starts. It scans a whole repository and proposes `.byte-stack/` assets, while `capture-playbook` saves the one workflow a run has proven. Each helper may run directly from the host. Invoke optional companion skills only when installed and relevant. On hosts without a dedicated Skill tool, read the selected skill’s installed SKILL.md. Use the host’s read, search and delegation equivalents.

## Capture

After a verified task in a Git worktree runs repo-specific steps or checks that are likely to recur in the repository and that no existing playbook covers, append one line: `Reusable repo workflow detected (<key>): save to .byte-stack/<kind>/<key>? (y/N)`.
Never prompt on read-only Q&A (`investigation.md`), meta playbooks (`session-pickup.md`, `worktree-cleanup.md`), one-offs, failed, unverified or interrupted runs, `byte-agent` delegates, headless runs, when the user opted out earlier, or when `.byte-stack/.no-capture-prompt` exists.
Only after the user opts in, resolve `references/capture-playbook.md` and run `byte-stack capture-playbook` (`--dry-run` first).

## Cleanup

At the end of the run, list any worktrees, branches, run folders, or other temporary files it created. Append `Clean up the worktrees and temporary files this run created? (y/N)` once on its own line. Never prompt for read-only Q&A, `byte-agent` delegates, headless runs, or when the run created nothing. Remove nothing without a yes. On yes, resolve and follow the `worktree-cleanup` playbook.

## Delegation

Use an available delegate only when permitted. Give it the absolute target worktree, its playbook key, scope, expected result and allowed actions. The brief carries the playbook and must never hold a versioned plugin cache path. It must resolve assets in its assigned checkout. Inherit the host selection unless the user or applicable repo policy specifies a supported target. Report an unavailable explicitly requested target. For a structured scout, implementation or review brief, resolve `references/subagents.md` and follow it.

Prefer `rg` for search. Keep parallel writes in separate worktrees, run the repository's documented checks, and verify the result at the normal entry point. Include remaining uncertainties in the handoff.
