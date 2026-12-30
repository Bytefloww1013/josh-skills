---
skills: leaving-pr-comments
principles: principle-fix-root-causes, principle-test-behavior-not-implementation
optional-companions: blast-radius, arch-skills:pr-erosion-check
---

# Code review

Use when: Review an existing pull request, branch or patch for bugs, repository fit and risk, and post the findings when asked. Not for preparing your own change (use opening-a-pr), an author's fix loop (use review-loop) or a multi-model council (use council-review).

1. Establish the PR or branch, its base and head SHAs, its goal and its linked issue. Read the repository's instructions, with `CODING_STANDARDS.md`, `AGENTS.md` and `docs/standards.md` when present.
2. Fill the reviewer brief from a checkout at that head: `byte-stack fill-brief reviewer --values <values.json> --out <reviewer brief>`. `byte-stack fill-brief --keys reviewer` lists the values. Give the brief to a fresh read-only reviewer session. If you can't delegate, follow the brief yourself and say that the review was not independent.
3. Run `byte-stack check-report reviewer <report.md>` until it exits 0. Read the verdict and check the evidence for each finding at its `path:line`. On `NEEDS_INVESTIGATION`, send the open questions to a scout, then review again.
4. Optionally run `arch-skills:pr-erosion-check` for scope beyond the issue and agent shortcuts, and `blast-radius` for effects outside the diff. Report what each concluded, or that it was not installed.
5. Stay read-only unless the user asks for fixes. Give each finding a severity, a place, its evidence and the smallest fix. Trace it with `principle-fix-root-causes`, and judge the tests with `principle-test-behavior-not-implementation`.
6. Post only when the user authorizes it. Follow `leaving-pr-comments`. Write each body with `technical-writing`, then run `unslop`. Check it for secrets, and save it with its `<file>.claims` per `references/claims.md`. Send each `JUDGEMENT` claim to a claims refuter. Post after `byte-stack check-claims` passes.
7. Report the verdict, the findings, any posted links, the checks you ran and what remains uncertain. Don't merge. If the user asks to land the PR, follow the `shipping` playbook.
