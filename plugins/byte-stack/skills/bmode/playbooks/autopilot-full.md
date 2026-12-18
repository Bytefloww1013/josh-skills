---
skills: technical-writing, unslop
principles: principle-separate-before-serializing-shared-state, principle-guard-the-context-window, principle-prove-it-works
optional-companions: byte-handoff
---

# Autopilot full

Use when: Complete a queue of independent issues through review and authorized landing.

1. Order the queue by dependency. At run start, run `assets.py record --out <manifest> [--watch <rule file> ...]` at the run root. From another worktree, add `--project <session project dir>` to `record` and `check`. If the root changes, follow step 2. Confirm `record` exits 0 and the manifest exists.
2. Before each issue and as the final check before each merge, run `assets.py check --manifest <manifest>`. Continue only on exit 0.
   - On exit 1, stop. Fix any pinned path. Re-read each changed or added file from the new root and each changed watched file. Apply any new gate, repeat step 1's `record` command, report the version change and retry the check.
   - If `check` reports `orphaned:` or `record` exits 1 with `superseded by:`, switch immediately to the named root for every later `record`, `resolve` and `check`. Retry a failed `record` there.
   - On exit 2, stop and report the error.
3. Start each independent issue in its own checkout. Confirm its starting head matches the target base.
4. Before any `gh` post (issue, PR body or comment), write the body with technical-writing, then run unslop. Save the body and `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter first. Post only after `scripts/check_claims.py` passes on the file.
5. Build, verify and review each change separately. Record the results for that issue.
6. Before landing, record a disposition for every finding in each `PASS_WITH_CHANGES` review. Mark it fixed with the commit, answered with the reason, or moved with a link to the filed issue.
7. If a fix pass abandons a fix, leaves a finding unfixed, accepts a behavioral regression, turns a finding into a documented limit or test expectation, or narrows a contract, stop. Open the PR if authorized or leave it open. Queue merge authorization does not cover these decisions. Ask the user and record the pending decision as a merge blocker.
8. If a fix pass changes runtime behavior or changes test expectations to accept a limit, get a fresh independent review before landing. Record the verdict from a new reviewer who did not raise the finding.
9. Open or merge PRs only as the queue authorizes. Before each merge, resolve `scripts/pr_review_status.py` and run `python3 "<script path>" <PR URL>`. Read every review and comment it prints. Apply steps 6 through 8 to every review and fix pass. Fix or answer each finding, resolve its thread, push and wait for checks. Repeat until the script exits 0 on the head you will merge.
10. Run step 2 right before the merge call. If drift adds or changes a gate, apply it and repeat both checks in order. Merge only the reviewed head immediately after `assets.py check` exits 0.
11. For each issue, record the head, checks and remaining blockers.

Keep the coordinator to the queue and one result line per issue. Run each issue in a fresh child and read its report with `check-report.py --summary`.
