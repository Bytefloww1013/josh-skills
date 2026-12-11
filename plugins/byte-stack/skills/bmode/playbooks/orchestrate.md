---
principles: principle-separate-before-serializing-shared-state, principle-guard-the-context-window, principle-prove-it-works
---

# Orchestrate

Use when: Coordinate independent work across multiple tasks.

Map ownership, dependencies, and acceptance tests. Give each writer an isolated checkout per `principle-separate-before-serializing-shared-state`. Pass a bounded brief and a target worktree to each delegate per `principle-guard-the-context-window`. Verify the actual patch and reported checks per `principle-prove-it-works` before integrating dependent work. Before posting text a delegate drafted, run `scripts/check_claims.py` on its body file and claims file (`references/claims.md`), and send each `JUDGEMENT` claim to a fresh claims refuter. For parallel fan-out or races that return one report, the user starts `/swarm` instead.
