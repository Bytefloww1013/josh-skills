---
use-when: "Apply before you measure, and before you trust, report, or act on a number you measured: a speedup, a regression, a throughput, a latency, or an eval result. Also apply before you report a count from a text search."
---

# Explain the Number

The first two rules are for a number you measured. For a count from a text search, start at the third.

- **Write the decision before you run.** Name the result that would change a decision, and the noise floor. Stop when the run-to-run spread is larger than the effect.
- **Ask "why not double?"** Name the resource or code path that bounds the result, such as a core, a lock, the disk, the network, or the load generator itself. Get it from a profile or from system counters taken during a run, then map it to source. A guess from reading the code is not a limiter. If you cannot say why the number is not twice as good, you do not know what you measured.
- **List what else the number could be measuring, and rule out each one with evidence.** The usual suspects are errors, skipped or cached work, code that never ran, an untuned side (one left on default settings), noise, and a piece too small to matter end to end.
- **Keep the evidence with the number.** Put the run count, the spread, and the limiter in the notes or a linked artifact. For a count from a text search, give the pattern and the scope searched instead.

For a performance number, run the before and the after with the same command, data, machine, and runtime version, alternate them, and repeat until you know the run-to-run spread. For an eval result, ask the same of the trials: did every run do the task, does the gap hold across trials and models, and does the scenario matter. For a count from a text search, widen the pattern once and read what it newly matches before you report it. Add the new matches that are real to the count, leave out the rest, and give both patterns as evidence.

You skipped this when a run started without the result that would change a decision, when the evidence behind a number has no run count, no spread, or no named limiter, or when the time saved is larger than the time the changed piece took. For a count from a text search, you skipped this only when you reported the count without widening the pattern once and reading the new matches, or when the evidence has no pattern or no scope searched.

Distinct from [Prove It Works](principle-prove-it-works.md), which checks that an output is real.
