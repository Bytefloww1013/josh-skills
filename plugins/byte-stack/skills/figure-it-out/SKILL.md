---
name: figure-it-out
description: "Design and run an auditable playbook for a large task that no existing playbook covers. Manual only (/figure-it-out)."
disable-model-invocation: true
---

# Figure it out

When a large task matches no playbook, design one. The deliverable before any code is the workflow itself: phases that scale rigor to the task, run the scientific method, and leave a decision log a human can audit after stepping away.

## Start

1. **Load the rules you work under.** Under bmode, read bmode's `SKILL.md` if you haven't this session. Its repo rules and gates win over this skill. Outside bmode, follow the repo's AGENTS.md or CLAUDE.md.
2. **Load each principle as you reach it.** A `principle-*` name here is a reference card of bmode. When its step comes up, run `sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve references principles/<name>` and read the file. In a selective install without bmode, disclose the missing cards and proceed with the principles stated here.
3. **Open a todolist** with the phases below as items.
4. **Make the log.** Create `decision-log.md` in the run's working folder: the repo's git-ignored `tmp/` when it has one, otherwise the session scratchpad. Under bmode with a feature plan, the log lives in the plan's `## Decisions` instead.

## Phase A: Frame

Ground first, then commit. Don't start the run until you can state:

- **Done**, as a falsifiable predicate: a check that can fail (`principle-prove-it-works`).
- **Scope**, in numbers: rough units and effort, plus the blockers grounding surfaced. Use `byte-stack:how` to ground any subsystem you don't already understand.
- **Rigor level**, biased high. One-way doors and changes with a wide blast radius get more. Reversible, low-stakes steps get less. Rigor means gates and artifacts, not "try harder".

Present the framing and its tradeoffs before you start a long run. Reversible work proceeds without asking (`principle-never-block-on-the-human`), but a multi-hour run earns one checkpoint with the user.

## Phase B: Design the workflow

Break the work into small units that each land on their own. Put the riskiest unknown first. Put scaffold and verification before features (`principle-foundational-thinking`).

- **Harness first.** Build the verification harness before the work, and capture the baseline from the state before the change, so each check reads "old value against new value".
- **Design choices.** For a one-way-door design decision, read the installed SKILL.md of `byte-stack:architect` and follow it. Hosts list it for the user only. It builds two plans and picks one with the arch-skills reviews. Skip it for mechanical work whose shape is already concrete. A second architect run over a settled design is over-engineering (`principle-laziness-protocol`).
- **Fan-out.** Parallelize only across seams, and give each worker its own worktree or branch (`principle-separate-before-serializing-shared-state`). Don't over-fan. Pick each subagent's model and reasoning level by the repo's subagent policy. Otherwise inherit the host default.
- **Write the phase list down.** That list is what the human reviews. Add it as the first entry in the decision log.

Then run the design. Add its steps to the todolist as concrete items between the Phase C and Phase D entries. Run each under the Phase C loop, and add a log row as each step lands rather than saving the log for the end.

## Phase C: Run the loop

Each unit is an experiment. State the hypothesis, make the smallest change, measure against the predicate on the real artifact, and keep the change if it advanced or revert it if it didn't. Check each unit before you start the next, rather than batching checks at the end (`principle-sequence-verifiable-units`).

- **Check the artifact, not a report.** When something passes too easily, suspect how you observed it before you trust the system.
- **Pair delegated work with a judge.** If a worker games the gate, reset and tighten its contract. If the gate itself is wrong, fix the gate in its own change rather than routing around it (`principle-attack-the-premise` when two fixes have failed the same gate).
- **Three verdicts only:** VERIFIED, NOT VERIFIED, or INCONCLUSIVE. Inconclusive is not a pass. Don't hide a negative.

## Phase D: Keep the decision log

The log, together with the diff, is what lets the human come back and trust the work. Add one row per step:

| Step | Hypothesis | Change | Measurement | Verdict | Decision and why |
| --- | --- | --- | --- | --- | --- |

- Log every decision you made without asking, with its reason, so the human can correct it.
- Log reverted steps too. A negative result is evidence.
- For ambitious work, commit the log with the change so the reviewer reads it in the PR. A log in the git-ignored `tmp/` or the session scratchpad is not tracked, so first copy it to a tracked path: next to the repo's plans or decision records, otherwise `docs/decision-log-<topic>.md`. If the repo ignores that path or does not keep working plans, leave the log where it is and include the relevant decisions in the review handoff.

## Phase E: Verify and hand back

Check the whole result against the Phase A predicate on the real product, not only the harness. Encode any correction that came up twice as a gate, a lint rule, a check or a script, so that it can't land again without a failure.

**Reply:** the playbook you designed, the rigor level and why, the decision-log path, what is verified against the predicate, and what is still open.
