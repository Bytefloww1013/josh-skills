---
principles: principle-explain-the-number, principle-fix-root-causes
---

# Perf issue

Use when: Investigate a measured performance regression, or make a measured hot path faster.

Fix the target and stop condition. Reproduce with a representative workload. Record the version, input, environment and baseline distribution. Profile the hot path, change one cause, then repeat the same measurement and correctness checks. Report both measurements and their variability. Write the report with `unslop`.
