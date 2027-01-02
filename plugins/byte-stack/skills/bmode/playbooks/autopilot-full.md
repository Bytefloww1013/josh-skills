---
principles: principle-separate-before-serializing-shared-state, principle-guard-the-context-window, principle-sequence-verifiable-units, principle-never-block-on-the-human
optional-companions: byte-handoff
---

# Autopilot full

Use when: Complete a queue of independent issues, or carry one authorized task to its exit condition, through review and authorized landing.

1. Record the acceptance condition and the branch and authorization limits. Order a queue by dependency. At run start, run `byte-stack assets record --out <manifest> [--watch <rule file> ...]` at the run root, and handle its exit code as `workflows/manifest-drift.md` says. A short single task with at most one merge needs no manifest.
2. If the run recorded a manifest, run `byte-stack assets check --manifest <manifest>` before each issue. Continue only on exit 0. Otherwise stop and follow `workflows/manifest-drift.md`.
3. Start each independent issue in its own checkout. Confirm its starting head matches the target base.
4. At any step, before any `gh` post (issue, PR body or comment), write the body with `technical-writing`, then run `unslop`. Save the body and `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter first. Post only after `byte-stack check-claims` passes on the file. This also covers text that a delegate drafted.
5. Build, verify and review each change separately, in slices that you can check one at a time. Record the results for that issue.
6. Before landing, record an outcome for every review finding: `fixed`, `answered` or `moved`, as "Settle each finding" in `workflows/merge-gate.md` defines them.
7. If a fix pass meets an escalation stop in that section, stop and ask the user. Queue merge authorization does not cover these decisions.
8. If a fix pass changes runtime behavior or changes test expectations to accept a limit, get the fresh independent review that the section describes before landing. Continue only on the verdicts it allows.
9. Open or merge PRs only as the queue authorizes. Right before each merge, run `sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate <PR URL> [--manifest <manifest>]` and handle its exit code as `workflows/merge-gate.md` says. Apply steps 6 through 8 to every review and fix pass.
10. Merge only the reviewed head, immediately after the merge gate exits 0 on it.
11. For each issue, record the head, checks and remaining blockers.

Keep the coordinator to the queue and one result line per issue. Run each issue in a fresh child and read its report with `byte-stack check-report --summary <report.md>`.

**One task.** Skip the queue and child steps. Work in verifiable slices, rerun the checks after each, and track changed assumptions. Stop at the exit condition, or at a concrete dependency that needs the user. If interrupted, write a handoff with `byte-handoff`.

**Parallel writers.** Map ownership, dependencies and acceptance tests first. Give each writer an isolated checkout, a bounded brief and an absolute target worktree. Check the actual patch and rerun the reported checks before you integrate dependent work. For parallel fan-out or races that return one report, the user starts `/byte-swarm` instead.
