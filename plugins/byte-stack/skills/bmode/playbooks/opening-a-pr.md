---
skills: file-pr
optional-companions: review-loop, leaving-pr-comments, blast-radius, arch-skills:pr-erosion-check
---

# Opening a pr

Use when: Prepare a tested change for pull request review.

Verify scope against the issue and run the repository checks. Optionally run `blast-radius` to check effects on callers. Get the review that the repo names, or run `review-loop` if installed. Optionally run `arch-skills:pr-erosion-check` if installed. Use `file-pr` for the title and body and `leaving-pr-comments` for any replies. Use the repo's PR template and Conventional Commit title where applicable. Write the PR body and commit messages with `technical-writing`, then run `unslop` on them. Before any `gh` post, save the body to a file with its `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter, and run `byte-stack check-claims` until it passes. Resolve outstanding findings, confirm authorization to publish, then verify the PR base and head.

For repositories using the shared issue convention, name the branch `<descriptor>/<action>-issue<N>-<description>` and use its corresponding Conventional Commit type in the PR title. Check the base branch and head before publishing. Squash-merge only when authorized and consistent with the repository’s merge policy, and only after the merge gate (`byte-stack merge-gate`) exits 0 on the head you merge. Follow `workflows/merge-gate.md` for its exit codes and for each review finding.
