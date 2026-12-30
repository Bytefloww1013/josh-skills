---
principles: principle-explain-the-number
---

# Eval

Use when: Measure the effect of a change to a prompt, skill, playbook, agent instruction or process against a baseline. Not for building a new skill (use authoring-a-skill) or polishing wording (use sharpen).

Choose representative tasks with observable pass criteria, including a case that should stay unchanged. Fix the baseline, target and stop condition. Run the baseline and candidate with the same runner and settings. Change one variable per trial and record the hypothesis, before, after and uncertainty. Keep a change only when its effect reproduces. For on-demand two-arm plugin evaluations, resolve and follow `references/plugin-evals.md`. Record outputs, failures and run-to-run variation.
