---
skills: how, blast-radius, unslop
principles: principle-fix-root-causes, principle-attack-the-premise, principle-test-behavior-not-implementation, principle-prove-it-works
optional-companions: arch-skills:state-machine-audit
---

# Bug fix

Use when: Reproduce and fix a reported defect.

Reproduce the observed failure with the smallest realistic input. Record expected and actual behavior. Use `how` when subsystem flow is unclear. Apply `principle-fix-root-causes` to trace the first incorrect state and test a falsifiable cause. If two fixes with the same premise fail, apply `principle-attack-the-premise`. For invalid state or transition bugs, optionally run `arch-skills:state-machine-audit` if installed. Add a regression test at the public seam when practical, with `principle-test-behavior-not-implementation`. Run it against the failing and the fixed versions, with `principle-prove-it-works`. If the fix changes shared behavior, run `blast-radius`. Run `unslop` on any text the fix adds or changes that a user of the product sees, such as an error message. Remove temporary diagnostics and rerun related checks.
