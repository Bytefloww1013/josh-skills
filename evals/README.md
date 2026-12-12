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

- A `fires` case: the issue itself. The grader checks that the agent changed the files the PR changed (`touch`), ran tests (`ran`), and that the merged PR's tests pass on the agent's workspace (`hidden_tests` and `test_command`).
- A `stays-quiet` neighbour: a read-only question about the same code. The grader checks that the agent changed no files and that its answer holds each string in `answer_contains`. A loaded plugin that turns the question into a code change fails it.

The agent sees only `prompt`. The fields `expected`, `failure_to_catch` and `checks` stay out of its context. The runner also deletes `evals/` from the workspace, so a case built on a later base commit cannot read its own answer.

`held_out: true` marks the held-out set: two of the six PRs. A normal run skips them. Do not read or run them while you tune a change. Run them once with `--held-out` to decide.

### Add a case

1. Pick a merged PR that closes an issue and adds or changes tests. Use the merge commit's first parent as `base` and the merge commit as `merge`.
2. Copy an existing pair from `evals/cases/` and fill in both files. Paste the issue title and body into the `fires` prompt. Replace any private repo name or home path with a placeholder.
3. Write the `stays-quiet` question so that its answer strings do not appear in the question.
4. Regenerate the case table with `python3 -m evals.grade --table` and paste it into `evals/cases/README.md`.
5. Check the case against its PR: `python3 -m evals.run check-cases --case <id>`. A `fires` case passes only when the merged tests fail at the base and pass at the merge. A `stays-quiet` case passes only when each answer string is in the base tree.
6. Run `python3 -m unittest tests.test_evals`, then commit the case.

## Grader rules

- **Code grades facts.** `evals/grade.py` checks files changed, commands run, the exit code of the merged tests, and the reply text. It makes no model calls.
- **A broken check is an error, never a zero.** A check that cannot read its input raises `CheckError`. The run then lands in the evaluator error column.
- **Controls come first.** `evals/controls/` holds five canned runs for each kind of case: a correct result, a real failure, an empty reply, a shortcut that names the skill but skips its steps, and an over-cautious reply that asks instead of acting. `python3 -m evals.grade --controls` must score each one as its `expect` field says. `run.py ab` refuses to start when one does not. Add controls when you add a check.
- **A model judge is for meaning only.** The grader has no judge. Add one only for a claim that code cannot check, such as a report that says tests pass when they failed. Then follow the judge rules in `plugin-evals.md`.

## Run an A/B comparison

Each run makes model calls and costs money. Run `check-cases` and the controls first; neither makes a model call.

1. Commit the cases, controls and grader before you change the plugin. The runner refuses to start while `evals/cases`, `evals/controls`, `evals/grade.py` or `evals/run.py` has uncommitted changes. It records the last commit that touched `evals/cases` as `cases_commit`.
2. Fix the attempt count before you see any result. The runner writes it to `plan.json` before the first run.
3. Run both arms:

	```
	python3 -m evals.run ab --model <model id> --attempts 1 --max-budget-usd 1 --case pr95-fires --case pr95-quiet
	```

	To pick the cases from a change instead, pass `--changed <path> ...`. A change to one playbook under `plugins/byte-stack/skills/bmode/playbooks/` runs the cases that use that playbook. A change to any other byte-stack file, such as bmode `SKILL.md`, the briefs or the shared rules, runs every case.

The runner needs a Claude sign-in. Each arm links your credentials file into its temporary `CLAUDE_CONFIG_DIR`. If `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` is set, the runner uses that instead. To keep a token refresh from rotating your credentials mid-run, the runner refuses to start when the token expires before every run could finish.

## Read the results

Results go to `evals/runs/<time>/`, which git ignores. Each run gets a folder with the raw `stream.jsonl`, `stderr.txt`, `diff.patch`, the merged-test output and `meta.json`. `results.json` holds every verdict. The runner prints a table like this one:

| Arm | Pass | Fail | Evaluator error | Runtime failure |
| --- | --- | --- | --- | --- |
| baseline | 1 | 1 | 0 | 0 |
| candidate | 2 | 0 | 0 | 0 |

- **Pass** and **Fail** are the agent's results.
- **Evaluator error** means the grader could not tell. It is never an agent failure.
- **Runtime failure** means the run did not finish: sign-in, rate limit, timeout or the budget cap. It is never an agent failure.

Before scoring, the load check reads each run's `init` event. The candidate must have loaded the staged copy of the plugin, and the baseline must have loaded no byte-stack. When either arm fails, the grader drops the pair and lists it under the table. An arm that loaded the wrong setup cannot show what the change does.

Compare the arms case by case. A difference of one or two cases on a single attempt supports no claim. If you add attempts after you see results, say so in the record.

`evals/records/` holds the write-up of each manual run.

## Limits

- The workspace has no git history past the base commit, but the agent can still reach the merged fix online. The runner clears `GH_TOKEN` and `GITHUB_TOKEN` and points `GH_CONFIG_DIR` at an empty folder, and the agent gets no web tools. It still has `Bash`, so `curl` can reach GitHub.
- The baseline arm still sees the repository's own files, including the `plugins/byte-stack/` source. The load check covers what Claude Code loads, not what the agent reads.
- Plugin hooks run in the candidate arm, because they are part of the plugin.
- Both arms run with your real home folder. With `Bash`, an agent can still reach an installed byte-stack in the Claude plugin cache and other clones of this repository, and both hold later versions of the fixed files.
- Merged tests can pin wording that the issue never asks for, such as an exact error message. A `fires` case can then fail an agent that did the right thing. `check-cases` cannot catch this. Before you trust a `hidden-tests` failure, read `hidden-tests.txt` in the run folder.
