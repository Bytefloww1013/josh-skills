---
skills: review-loop, technical-writing, unslop
principles: principle-prove-it-works
optional-companions: file-pr, leaving-pr-comments, blast-radius, arch-skills:pr-erosion-check
---

# Opening a pr

Use when: Prepare a tested change for pull request review.

Verify scope against the issue and run the repository checks. Optionally run `blast-radius` to check effects on callers. Run `review-loop` or the review process named by the repo, and optionally run `arch-skills:pr-erosion-check` if installed. Use `file-pr` for the title and body and `leaving-pr-comments` for any replies. Use the repo's PR template and Conventional Commit title where applicable. Write the PR body and commit messages with `technical-writing`, then run `unslop` on them. Before any `gh` post, save the body to a file with its `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter, and run `scripts/check_claims.py` until it passes. Resolve outstanding findings, confirm authorization to publish, then verify the PR base and head.

For repositories using the shared issue convention, name the branch `<descriptor>/<action>-issue<N>-<description>` and use its corresponding Conventional Commit type in the PR title. Check the base branch and head before publishing. Squash-merge only when authorized and consistent with the repository’s merge policy, and only after the shipping playbook's review check (`scripts/pr_review_status.py`) and then, right before the merge call, its final `assets.py check` (from another worktree, add `--project <session project dir>` to `record` and `check`) both exit 0 on the head being merged (on exit 1 from the check, hard-stop, re-read changed files, re-record (from the new root `record` or `check` names when the loaded root was replaced, and use it for every later `resolve` and `check`) and repeat both; on exit 2, stop).
