# On-demand two-arm plugin evaluations

Two-arm evaluations measure whether a skill change alters agent output compared to a baseline. Run them strictly on demand from a local checkout, and keep them out of CI so CI makes zero model calls.

In `josh-skills`, the eval tooling for byte-stack changes lives in the top-level `evals/` folder. It holds cases built from merged PRs, a runner, a code grader and the grader's controls. Its `README.md` says how to add a case and run a comparison.

## Pair `fires` and `stays-quiet` prompts

Every evaluation case pairs two prompts that share vocabulary but have different owners.

- Write a `fires` prompt for the target task where the skill belongs.
- Write an adjacent `stays-quiet` prompt for a nearby task that another skill or plain workflow owns.
- Keep both prompts realistic and paraphrased so neither copies the skill description verbatim.
- To test a review, pair two changes instead of two prompts. Give both cases the same review prompt. Plant known defects in the `fires` change, and leave the `stays-quiet` change sound.

## Pin the runner and versions

Hold every other variable constant between the baseline arm and the candidate arm.

- Run the baseline arm without the candidate change and the candidate arm with it against the same prompt pairs.
- Build the candidate for each case from the case's base commit plus only the change you measure. A plugin copied from a later checkout can hold the case's merged fix. When the change does not apply at a case's base, or would put part of the merged fix into the candidate at any path, even with different line endings or trailing whitespace, leave that case out and report the file.
- Pin the exact model identifier, host CLI version, and checkout SHA before you start.
- Use any host runner that supports isolated baseline and candidate sessions. On Claude Code, `claude plugin eval` is one runner. On other hosts, run paired isolated CLI sessions with the same pinned settings.
- Record the pinned versions, runner command, and checkout SHA with the results.
- Run each arm where it cannot reach the answer. Your home folder, the plugin cache and other clones hold later versions of the fixed files. Confine each arm's commands to its own workspace, and limit network access to the model host. Linux Landlock limits outgoing TCP by port number on any host and does not limit UDP, so a port rule alone is not a host rule.
- Treat an arm that ran without confinement as a diagnostic, and leave it out of comparison scores.
- Give each arm its own copy of the sign-in, without the refresh token, so an arm cannot rotate your credentials. The agent and its tools can still read that copy. Keep it out of every record you save.

## Grade the reply delta

Measure the observable difference between baseline and candidate replies, not invocation telemetry alone.

- Score concrete differences in the final output, such as files edited, commands run, checks cited, or errors caught.
- Check the behaviour the task asks for, not the merged fix's wording. A test that pins an exact message or file layout can fail a correct result. List wrong fixes that the check must fail and correct fixes of another shape that it must pass, and run both lists against the check.
- Count a test run only with its result: the command must target the task, and the result must show a passing summary. Count a filtered run, or one from another folder, only for the tests its result shows passing. Do the same when you cannot tie a result to one run: a call that runs tests more than once, or a run whose output goes to a file. When the result shows a required test failing, give its module no credit from that call, whatever the call's other runs print.
- Accept a `stays-quiet` answer only after a result that shows its source: the file's text, or a search hit with its matching line, for a question about content, or the file names for a question about names. A line count, a match count or a search that prints only file names shows no content.
- Ask a `stays-quiet` question with one exact answer, and grade the whole answer. A reply that names the right words to deny them must fail. The `stays-quiet` case of a review pair has no such answer: grade its report, and fail it when the report blocks the sound change or the agent changes a file.
- Do not count `tool_used: Skill` alone as a pass. A loaded skill that produces no improvement fails the `fires` case.
- Fail the `stays-quiet` case when the candidate skill alters an unrelated reply or diverts the task from its owner.
- Run multiple trials when outputs vary, and report run-to-run variation alongside the pass rate.

## Freeze, hold out and separate errors

- Commit the cases before you make the change you measure, and record that commit with the results.
- Hold out about a third of the cases. Do not read or run them while you tune the change. Run them once to decide.
- Fix the number of attempts before you see results. Report any attempts you add afterwards.
- Report passes, failures, evaluator errors and runtime failures (sign-in, rate limit, timeout) in separate columns. Never score an error as an agent failure.
- Before you score a pair, confirm that the candidate arm loaded the changed plugin and the baseline arm did not. Drop and report a pair that fails this check.
- When a change touches a file that many playbooks load, such as bmode `SKILL.md`, the briefs or the shared rules, run the cases of every playbook that loads it. Report which of those playbooks have no case, because a comparison without them covers only part of the change.

## Use a model judge only for meaning

- Grade facts with code: files changed, commands run, tests passed, exit codes. Use a judge only for a claim that code cannot check, such as a report that says tests pass when they failed.
- Report a result that waits on a judge as pending. Keep it out of the pass and fail counts until the judge gives a verdict.
- Prefer a judge from a different model family than the agent.
- Spot-check the judge's highest and lowest scores against the run.
- When one judge score decides a borderline case, score it again with a second fresh judge. Report a disagreement as unresolved instead of picking a side.
