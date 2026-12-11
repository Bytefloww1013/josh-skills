---
skills: how, blast-radius
principles: principle-subtract-before-you-add, principle-laziness-protocol, principle-minimize-reader-load, principle-migrate-callers-then-delete-legacy-apis, principle-test-behavior-not-implementation
optional-companions: arch-skills:state-machine-audit
---

# Refactoring

Use when: Restructure an implementation while preserving its behavior.

Use `how` to confirm subsystem ownership and `blast-radius` to trace affected callers. Inventory callers, persisted formats, and public contracts. Follow Chesterton's Fence before you remove unfamiliar code, and write characterization tests where current behavior lacks coverage. Apply `principle-subtract-before-you-add`, `principle-laziness-protocol`, `principle-minimize-reader-load`, and `principle-migrate-callers-then-delete-legacy-apis`. Pin representative observable outcomes, including failure cases, with `principle-test-behavior-not-implementation`. Move one responsibility at a time and migrate every caller before retiring the old path. For stateful logic, optionally run `arch-skills:state-machine-audit` if installed. Compare behavior at the entry points and run the same checks on the result.
