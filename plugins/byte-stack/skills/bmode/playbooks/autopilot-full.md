---
skills: technical-writing, unslop
principles: principle-separate-before-serializing-shared-state, principle-guard-the-context-window, principle-prove-it-works
optional-companions: byte-handoff
---

# Autopilot full

Use when: Complete a queue of independent issues through review and authorized landing.

1. Order the queue by dependency. At run start, run `assets.py record --out <manifest> [--watch <rule file> ...]` at the run root. From another worktree, add `--project <session project dir>` to `record` and `check`. If `record` exits 1 with `superseded by:`, switch to the named root for every later `record`, `resolve` and `check`, re-read each listed changed or added file from that root, apply any new gate, report the version change and rerun `record` there. If `record` exits 2, stop and report the error. Continue when `record` exits 0 and the manifest exists.
2. Before each issue and as the final check before each merge, run `assets.py check --manifest <manifest>`. Continue only on exit 0.
   - On exit 1, stop. If `check` reports `orphaned:`, switch to the named root for every later `record`, `resolve` and `check`. Fix any pinned path. Re-read each changed or added file from the new root and each changed watched file. Apply any new gate, repeat step 1's `record` (with its `superseded by:` handling), report the version change and retry `check`.
   - On exit 2, stop and report the error.
3. Start each independent issue in its own checkout. Confirm its starting head matches the target base.
4. At any step, before any `gh` post (issue, PR body or comment), write the body with technical-writing, then run unslop. Save the body and `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter first. Post only after `scripts/check_claims.py` passes on the file.
5. Build, verify and review each change separately. Record the results for that issue.
6. Before landing, record a disposition for every finding in each `PASS_WITH_CHANGES` review: `fixed` with the commit, `answered` with evidence that no change is needed, or `moved` with a link to the filed issue. A moved finding stays unfixed in this PR, so step 7 applies unless the user already approved the deferral.
7. If a fix pass abandons a fix, leaves a finding unfixed, defers a finding to a follow-up issue without the user's approval, accepts a behavioral regression, turns a finding into a documented limit or test expectation, or narrows a contract, stop. Open the PR if authorized or leave it open. Queue merge authorization does not cover these decisions. Ask the user and record the pending decision as a merge blocker.
8. If a fix pass changes runtime behavior or changes test expectations to accept a limit, get a fresh independent review of the new head before landing, from a reviewer session separate from the implementor and from earlier reviews. Record its verdict. Continue only on `PASS`, or on `PASS_WITH_CHANGES` once every finding clears steps 6 through 8. On `BLOCKING` or `NEEDS_INVESTIGATION`, stop and report.
9. Open or merge PRs only as the queue authorizes. Before each merge, resolve `scripts/pr_review_status.py` and run `python3 "<script path>" <PR URL>`. Read every review and comment it prints. Apply steps 6 through 8 to every review and fix pass. Fix or answer each finding, resolve its thread, push and wait for checks. Repeat until the script exits 0 on the head you will merge.
10. Run step 2 right before the merge call. If drift adds or changes a gate, apply it, then repeat step 9's `pr_review_status.py` check and step 2's `assets.py check`, in that order. Merge only the reviewed head immediately after `assets.py check` exits 0.
11. For each issue, record the head, checks and remaining blockers.

Keep the coordinator to the queue and one result line per issue. Run each issue in a fresh child and read its report with `check-report.py --summary`.
