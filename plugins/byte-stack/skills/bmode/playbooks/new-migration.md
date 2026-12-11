---
skills: blast-radius
principles: principle-make-operations-idempotent, principle-sequence-verifiable-units, principle-outcome-oriented-execution, principle-prove-it-works
optional-companions: arch-skills:architecture-decision-review
---

# New migration

Use when: Change a persisted schema or migrate existing data.

Read the migration runner and existing migrations. Run `blast-radius` to find affected readers and writers. Before an irreversible schema or storage choice, optionally run `arch-skills:architecture-decision-review` if installed. Check reads and writes during rollout, existing rows, and interruption or retry with `principle-make-operations-idempotent`. Sequence multi-step changes with `principle-sequence-verifiable-units` and `principle-outcome-oriented-execution`, and generate artifacts with the project tooling. Apply the migration to disposable representative data, verify invariants with `principle-prove-it-works`, and exercise the supported recovery path.
