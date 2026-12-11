# On-demand two-arm plugin evaluations

Two-arm evaluations measure whether a skill change alters real agent output compared to a baseline. Run them strictly on demand from a local checkout, and keep them out of CI so CI makes zero model calls.

## Pair `fires` and `stays-quiet` prompts

Every evaluation case pairs two prompts that share vocabulary but have different owners.

- Write a `fires` prompt for the target task where the skill belongs.
- Write an adjacent `stays-quiet` prompt for a nearby task that another skill or plain workflow owns.
- Keep both prompts realistic and paraphrased so neither copies the skill description verbatim.

## Pin the runner and versions

Hold every variable constant between the baseline arm and the candidate arm.

- Run the baseline arm without the candidate change and the candidate arm with it against the same prompt pairs.
- Pin the exact model identifier, host CLI version, decoding settings, and checkout SHA before you start.
- Use any host runner that supports isolated baseline and candidate sessions. On Claude Code, `claude plugin eval` is one runner. On other hosts, run paired isolated CLI sessions with the same pinned settings.
- Record the pinned versions, runner command, and checkout SHA with the results.

## Grade the reply delta

Measure the observable difference between baseline and candidate replies, not invocation telemetry alone.

- Score concrete differences in the final output, such as files edited, commands run, checks cited, or errors caught.
- Do not count `tool_used: Skill` alone as a pass. A loaded skill that produces no improvement fails the `fires` case.
- Fail the `stays-quiet` case when the candidate skill alters an unrelated reply or diverts the task from its owner.
- Run multiple trials when outputs vary, and report run-to-run variation alongside the pass rate.
