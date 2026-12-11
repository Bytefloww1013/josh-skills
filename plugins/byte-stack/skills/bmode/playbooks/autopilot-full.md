---
skills: technical-writing, unslop
principles: principle-separate-before-serializing-shared-state, principle-guard-the-context-window, principle-prove-it-works
optional-companions: byte-handoff
---

# Autopilot full

Use when: Complete a queue of independent issues through review and authorized landing.

Order the queue by dependency. At run start, run `assets.py record --out <manifest> [--watch <rule file> ...]` at the run root (from another worktree, add `--project <session project dir>` to `record` and `check`). Before each issue, and before each merge as its final check, run `assets.py check --manifest <manifest>`: on exit 1, hard-stop, fix any pinned path, re-read each changed or added file from the new root and any changed watched file, apply any new gate, re-record with `record --out <manifest> [--watch <file> ...]` (when `record` exits 1 with `superseded by:` or `check` reported `orphaned:`, switch to the new root it names for every later `record`, `resolve` and `check`) and report the version change; on exit 2, stop and report. Start each independent issue from the target base in its own checkout. Build, verify and review each change separately. Open or merge PRs only within the authorization for that queue. Before each merge, resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Run the merge's `assets.py check` after that, right before the merge call; if it reports drift that adds or changes a gate, apply it and repeat both checks. Before any `gh` post (an issue, PR body or comment), write the body with technical-writing, run unslop on it, save it to a file with its `<file>.claims` per `references/claims.md` and run `scripts/check_claims.py` on it until it passes; send each `JUDGEMENT` claim to a claims refuter first. Record head, checks and remaining blockers for each issue.

Keep the coordinator to the queue and one result line per issue. Run each issue in a fresh child and read its report with `check-report.py --summary`. When the handoff guard's coordinator budget blocks delegate tools, finish the current issue and continue the queue in a fresh session (josh-skills #25).
