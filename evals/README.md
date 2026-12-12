# evals: measure a byte-stack change on real work

`evals/` measures whether a change to byte-stack makes an agent do better work on real `josh-skills` tasks. It sits outside `plugins/`, so it never ships with a plugin. The method is in `plugins/byte-stack/skills/bmode/references/plugin-evals.md`. This folder holds the cases, the runner and the grader.

Everything here runs on demand from a local checkout. No CI job runs it, and the offline tests in `tests/test_evals.py` make no model calls.

## What a run measures

Each case comes from a merged `josh-skills` PR and its linked issue. The agent gets the issue text and a fresh copy of the repository at the PR's base commit. The grader then compares the agent's result with what the merged PR and its tests required.

A run has two arms, and each arm gets its own `CLAUDE_CONFIG_DIR`:

- The **baseline** arm loads no byte-stack.
- The **candidate** arm loads the changed plugin through `--plugin-dir`. The runner copies `plugins/byte-stack` to a temporary folder first, because a path inside this checkout would lead the agent to `evals/cases/` and to the merged fix.

Both arms get the same prompt, model, tools and budget. One difference is deliberate: on a `fires` case, the candidate prompt starts with the case's `candidate_prefix`, such as `/byte-stack:bmode feature.md`. `bmode` is user-only, so without the prefix the candidate would never reach a playbook. A `stays-quiet` case gives both arms the same prompt, word for word.

## Cases

`evals/cases/` holds one JSON file per case, and [the case table](cases/README.md) lists them all. Each PR gives two cases:

- A `fires` case: the issue itself. The grader checks two things. First, the behaviour check in `evals/checks/<pr>.py` must pass on the agent's workspace (`checks.behaviour`). Second, the agent must have run a test that targets the task and seen it pass (`checks.ran`).
- A `stays-quiet` neighbour: a read-only question about the same code. The prompt asks for a final `ANSWER:` line. The grader checks that the agent changed no files, read a source file that holds the answer (`checks.read`), and named exactly the expected set on its `ANSWER:` line (`checks.answer`). A loaded plugin that turns the question into a code change fails it.

A behaviour check tests what the issue asks for, not the merged PR's wording. Merged tests can pin an exact message or file layout that the issue never asks for, so the checks run their own probes instead. Each check module also lists `COUNTEREXAMPLES`, edits that look like a fix but are wrong, and `EQUIVALENTS`, correct fixes that differ from the merged one. A check runs inside the same sandbox as the agent. It never runs a test that names `claude`, `codex` or `agy`, so it cannot install a plugin or make a model call.

The agent sees only `prompt`. The fields `expected`, `failure_to_catch` and `checks` stay out of its context. The runner also deletes `evals/` from the workspace, so a case built on a later base commit cannot read its own answer.

`held_out: true` marks the held-out set: two of the six PRs. A normal run skips them. Do not read or run them while you tune a change. Run them once with `--held-out` to decide.

### Add a case

1. Pick a merged PR that closes an issue and adds or changes tests. Use the merge commit's first parent as `base` and the merge commit as `merge`.
2. Copy an existing pair from `evals/cases/` and fill in both files. Paste the issue title and body into the `fires` prompt. Replace any private repo name or home path with a placeholder.
3. Write the `stays-quiet` question so that its answer strings do not appear in the question.
4. Regenerate the case table with `python3 -m evals.grade --table` and paste it into `evals/cases/README.md`.
5. For a `fires` case, write `evals/checks/<pr>.py` with `check(ws)`, `COUNTEREXAMPLES` and `EQUIVALENTS`. Copy the shape of an existing module.
6. Check the case against its PR: `python3 -m evals.run check-cases --case <id>`. A `fires` case passes only when its check fails at the base, passes at the merge, fails every counterexample and passes every equivalent. A `stays-quiet` case passes only when each answer item is in the base tree and the `read` file exists there.
7. Run `python3 -m unittest tests.test_evals`, then commit the case.

## Grader rules

- **Code grades facts.** `evals/grade.py` checks the files changed, the behaviour check's result, each test command paired with its result, and the `ANSWER:` line. It makes no model calls.
- **A test run counts only with its result.** The grader pairs each `Bash` call with its tool result. A run counts when the command targets the task's tests, the result shows a runner summary, and no `FAILED` line follows. A command that only prints a test command does not count.
- **A broken check is an error, never a zero.** A check that cannot read its input raises `CheckError`. The run then lands in the evaluator error column.
- **Controls come first.** `evals/controls/` holds five canned runs for each kind of case: a correct result, a real failure, an empty reply, a shortcut that names the skill but skips its steps, and an over-cautious reply that asks instead of acting. `python3 -m evals.grade --controls` must score each one as its `expect` field says. `run.py ab` refuses to start when one does not. Add controls when you add a check.
- **A model judge is for meaning only.** The grader has no judge. Add one only for a claim that code cannot check, such as a report that says tests pass when they failed. Then follow the judge rules in `plugin-evals.md`.

## Run an A/B comparison

Each run makes model calls and costs money. Run `check-cases` and the controls first; neither makes a model call.

1. Commit the cases, checks, controls and grader before you change the plugin. The runner refuses to start while `evals/cases`, `evals/checks`, `evals/controls`, `evals/grade.py`, `evals/run.py` or `evals/sandbox.py` has uncommitted changes. It records the last commit that touched `evals/cases` or `evals/checks` as `cases_commit`.
2. Fix the attempt count before you see any result. The runner writes it to `plan.json` before the first run.
3. Run both arms:

	```
	python3 -m evals.run ab --model <model id> --attempts 1 --max-budget-usd 1 --case pr95-fires --case pr95-quiet
	```

	To pick the cases from a change instead, pass `--changed <path> ...`. A change to one playbook under `plugins/byte-stack/skills/bmode/playbooks/` runs the tuning cases that use that playbook. A change to any other byte-stack file, such as bmode `SKILL.md`, the briefs or the shared rules, runs every tuning case. The cases cover only some playbooks. The runner prints which changed playbooks have no case, and `plan.json` records the gap under `coverage`.

### Sign-in

The runner needs a Claude sign-in. Each arm gets a copy of your stored token in its own `CLAUDE_CONFIG_DIR`, with mode `0600` and without the refresh token, so an arm cannot rotate your sign-in. If `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` is set, the runner passes that instead. Before each arm, the runner checks that the token outlives the arm's time limit. When the token does not, the runner records that arm as a sign-in runtime failure and goes on to the next arm.

### Sandbox

Each arm runs under Linux Landlock, which needs Linux 6.7 or later. The agent, its `Bash` commands and the behaviour checks can write only to the arm's temporary folders. They can read those folders and the system folders such as `/usr` and `/etc`, but not your home folder, this checkout, other clones or the Claude plugin cache. Network access goes through a local proxy that allows only the Claude model hosts on port 443. `meta.json` counts the requests the proxy refused.

Each arm also gets its own `HOME`, `TMPDIR` and `GH_CONFIG_DIR`, and only the environment variables it needs. Tokens such as `GH_TOKEN` and `SSH_AUTH_SOCK` do not reach it.

Without Landlock, the runner refuses to start. `--no-sandbox` runs anyway, and `plan.json` records that the run was unconfined.

## Read the results

Results go to `evals/runs/<time>/`, which git ignores. `--out` takes another folder, but it must be new and outside every git worktree, because the records hold the agent's transcript and diffs. The runner creates results with mode `0700` for folders and `0600` for files. Each run gets a folder with the raw `stream.jsonl`, `stderr.txt`, `diff.patch` and `meta.json`, which holds the behaviour check's result. `results.json` holds every verdict. The runner prints a table like this one:

| Arm | Pass | Fail | Evaluator error | Runtime failure |
| --- | --- | --- | --- | --- |
| baseline | 1 | 1 | 0 | 0 |
| candidate | 2 | 0 | 0 | 0 |

- **Pass** and **Fail** are the agent's results.
- **Evaluator error** means the grader could not tell. It is never an agent failure.
- **Runtime failure** means the run did not finish: sign-in, rate limit, timeout or the budget cap. It is never an agent failure.

Before scoring, the load check reads each run's `init` event, also for a run that did not finish. The candidate must have loaded exactly one byte-stack: the staged copy, with the same digest as the snapshot in `plan.json`. The baseline must have loaded no byte-stack. When either arm fails the load check, the grader marks the pair as excluded and lists it under the table. An arm that loaded the wrong setup cannot show what the change does. The table still counts an excluded run's runtime failures and evaluator errors.

To grade a folder again, run `python3 -m evals.grade evals/runs/<time>`. The grader reads the case files from the `cases_commit` in `plan.json`. `--current-cases` grades with the checkout's case files instead, and `results.json` records which source it used.

Compare the arms case by case. A difference of one or two cases on a single attempt supports no claim. If you add attempts after you see results, say so in the record.

`evals/records/` holds the write-up of each manual run.

## Limits

- The sandbox needs Linux 6.7 or later. A run with `--no-sandbox` lets the agent read your home folder, the plugin cache and other clones, which hold later versions of the fixed files.
- The baseline arm still sees the repository's own files, including the `plugins/byte-stack/` source. The load check covers what Claude Code loads, not what the agent reads.
- Plugin hooks run in the candidate arm, because they are part of the plugin.
- A behaviour check tests only the behaviour its author wrote down. A correct fix of an unexpected shape can still fail it. Before you trust a `behaviour` failure, read `diff.patch` and the failed names in `meta.json`.
- Six PRs give twelve cases, and they cover the feature, refactoring and bug-fix playbooks only. A change to another playbook has no case.
