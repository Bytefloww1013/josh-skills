---
skills: in-your-own-words
principles: principle-foundational-thinking, principle-outcome-oriented-execution, principle-sequence-verifiable-units
optional-companions: how, architect, arch-skills:architecture-decision-review
---

# Multi phase plan

Use when: Design a change that spans several PRs or phases before implementation. Not for a feature that fits one PR (use feature).

When a user can answer, restate the goal with `in-your-own-words` and wait for the correction. Then state the goal, inputs, constraints, and open decisions. Inspect the owning source with `how`. If an unresolved design choice shapes the plan, use `architect`. Apply `principle-foundational-thinking`, `principle-outcome-oriented-execution`, and `principle-sequence-verifiable-units` to split the work into vertical slices with dependencies and observable exit criteria. Optionally run `arch-skills:architecture-decision-review` for boundary choices if installed. Identify irreversible steps and obtain required approval before building.

Record checkboxes for actionable slices and a verification command for each phase. Write the plan with `technical-writing`, then run `unslop` on it. Keep working plans in the location prescribed by the repo and commit completed phases according to its convention.
