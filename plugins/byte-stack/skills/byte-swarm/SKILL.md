---
name: byte-swarm
description: "Fan out N parallel workers, drain them, and return one report. Manual only (/byte-swarm)."
disable-model-invocation: true
---

# Byte Swarm

## Start

Open a todolist with one entry per phase before launching anything.

1. Frame
2. Fan out
3. Aggregate
4. Report

## Phase A: Frame

1. State the done predicate and the artifact or report the swarm must return.
2. Choose the shape. Partition into slices, race N workers on identical briefs, or mix both. For a race or mixed shape, declare `first pass`, `rank all`, or `best-of` before spawning. Each rule waits for every worker to end and cancels none.
   - `first pass`: the first worker to return `PASS` wins. Report the other results too.
   - `rank all`: order every valid result by the metric or evidence that the brief names, and report the full order.
   - `best-of`: pick the one best valid result by the metric or evidence that the brief names as the selected answer.
3. Honor a user-selected worker and the repository’s policy. Otherwise inherit the available host default.
4. Give each worker its own writable output when it writes. When workers verify or measure commits, each brief names the exact SHAs. A measurement brief also names the method (sample count, what one sample is, order). The worker records both in its result.

## Phase B: Fan out

Spawn all N workers in one message.

Every brief stands alone. Include the goal, scope, exact slice or race arm, how to verify, and what to report. End each brief with this report form:

```text
RESULT: PASS | ISSUES | BLOCKED
SLICE: <slice or race arm>
METHOD: <SHAs and method, when the brief names them>
- <path:line or command output>: <what it proves>
NOT COVERED: <what you didn't check>, or none
```

Tell workers to start no subagents and to stay inside their slice. A worker that can prove a defect reports `ISSUES` and lists every issue it can prove, not only the first.

A worker that ends without a terminal result has dropped out. Phase C says how to handle it.

## Phase C: Aggregate

Wait for every worker to end, then read the terminal results. Respawn a worker at most once, with the same brief.

- **Invalid result.** Drop a result that does not record the SHAs and method its brief names, and respawn that worker. After a second miss, record a gap.
- **Dropout on a required coverage slice.** Respawn the worker. After a second dropout, record a gap.
- **Dropout in a race arm or an optional slice.** Go on with N-1 and note the dropout.

A gap does not count as a pass. For coverage, every required slice needs a result, so a gap in one means the coverage failed. For a race, apply the selection rule declared in Phase A. Do not paste raw worker dumps.

## Phase D: Report

Return one consolidated in-chat report with a result table, issue one-liners, gaps or dropouts, and when used, the race rule and selected answer.
