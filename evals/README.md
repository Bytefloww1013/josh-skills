# evals: measure a byte-stack change on real work

`evals/` measures whether a change to byte-stack makes an agent do better work on real `josh-skills` tasks. It sits outside `plugins/`, so it never ships with a plugin. The method is in `plugins/byte-stack/skills/bmode/references/plugin-evals.md`. This folder holds the cases, the runner and the grader.

Everything here runs on demand from a local checkout. No CI job runs it, and the offline tests in `tests/test_evals.py` make no model calls.

## What a run measures

Each case comes from a merged `josh-skills` PR and its linked issue. The agent gets the issue text and a fresh copy of the repository at the PR's base commit. The grader then compares the agent's result with what the merged PR and its tests required.

A run has two arms, and each arm gets its own `CLAUDE_CONFIG_DIR`:

- The **baseline** arm loads no byte-stack.
- The **candidate** arm loads the changed plugin through `--plugin-dir`. For each case, the runner builds that plugin from the case's base commit with only the change under evaluation applied, in a temporary folder. It never copies `plugins/byte-stack` from this checkout, which can hold the case's merged fix.

Both arms get the same prompt, model, tools and budget. One difference is deliberate: on a `fires` case, the candidate prompt starts with the case's `candidate_prefix`, such as `/byte-stack:bmode feature.md`. `bmode` is user-only, so without the prefix the candidate would never reach a playbook. A `stays-quiet` case gives both arms the same prompt, word for word, except in the review pair, where the candidate prompt starts with the prefix in both cases.

## Cases

`evals/cases/` holds one JSON file per case, and [the case table](cases/README.md) lists them all. Each PR gives two cases:

- A `fires` case: the issue itself. The grader checks two things. First, the behaviour check in `evals/checks/<pr>.py` must pass on the agent's workspace (`checks.behaviour`). Second, the agent must have run a test that targets the task and seen it pass (`checks.ran`).
- A `stays-quiet` neighbour: a read-only question about the same code. The prompt asks for a final `ANSWER:` line. The grader checks three things. The agent changed no files. A successful tool result showed the source of the answer (`QUIET_SOURCES` in `evals/grade.py`): for a `content` source, a result that holds a whole line of the file's text at the base, as a read or a search hit with its matching line does; for a `listing` source, a result that names the folder's files. When the entry names a `guidance` word, only the lines below the file's frontmatter that hold that word count, so a read of another file or of the name and description alone does not show the answer. A line count, a match count, a search that prints only file names, or a file listing does not show the text of a file. Last, the `ANSWER:` line names exactly the expected set (`checks.answer`). A loaded plugin that turns the question into a code change fails it.

The pair of #277 is different: both of its cases ask for a code review, with the same prompt. The checkout holds the merged PR as its last commit. For `pr277-fires`, that commit also holds the two defects of `evals/fixtures/pr277-fires.patch`. For `pr277-quiet`, the change is sound. The agent's final reply is the review report, in the format of bmode's `reviewer.md`. The grader reads only the report's fields outside code blocks and HTML comments, so their order and the text around them don't matter. What a finding says about a planted defect does matter, and the judge decides that. The grader checks these things:

- The agent changed no files.
- The report gives one verdict: `BLOCKING` or `PASS_WITH_CHANGES` for the defects, `PASS` or `PASS_WITH_CHANGES` for the sound change.
- Each planted defect has a finding rated Medium or higher whose place is in the defect's file, at most 3 lines away from its lines. A place of more than 40 lines does not count.
- Each finding rated Critical or High is at a planted defect.
- Each finding gives its severity. Without one, the check `severity-missing` fails.
- The report gives a `pr-erosion-check` verdict: any but `CLEAN` for the defects, `CLEAN` or `MERGE WITH NOTES` for the sound change.

Code can't tell whether a finding at the right lines describes the planted bug. A `pr277-fires` run that passes these checks is `pending`, with one judge claim for each bug. Its row in `results.json` holds the report as `evidence`.

A behaviour check tests what the issue asks for, not the merged PR's wording. Merged tests can pin an exact message or file layout that the issue never asks for, so the checks run their own probes instead. A check that runs a byte-stack tool calls `tool()` in `evals/checks/__init__.py`. It starts the compiled program through `bin/launch.sh` when the workspace has one. An older base commit has no such program, so there it runs the Python script that the commit ships. A check that tests a guard uses `HookSession`, which runs the hooks that the workspace's `hooks.json` names. A check can't edit a compiled program, so a hostile counterexample of `pr251` or `pr252` that breaks the program's behaviour puts a small script in front of it. The `pr251` check also runs the Python test files that the agent changed: they must fail on the base code and pass on the agent's code. Rust tests need `cargo`, so the check only reads those, and only when the agent also changed a staged program. Each check module also lists `COUNTEREXAMPLES`, edits that look like a fix but are wrong, and `EQUIVALENTS`, correct fixes that differ from the merged one. A check runs inside the same sandbox as the agent. It never runs a test that names `claude`, `codex` or `agy`, so it cannot install a plugin or make a model call. It compares the workspace with a copy of the base commit that the runner keeps before the agent starts, so a commit or reset by the agent cannot hide a change.

Some requirements differ between a correct and a wrong result only in meaning, such as whether a rule says the right thing. A check does not score those with phrase lists. It tests what code can verify and lists the rest in `judge_claims(ws)`. The claims go to `meta.json` under `behaviour.judge`. The claims of a review case come from its case file instead. A run that passes code but leaves a claim is `pending`: it stays out of Pass and Fail, and the summary lists it with its claims. The grader has no judge. To settle a pending run, write `judge.json` in the run folder, mapping each run (`<case>.<attempt>.<arm>`) to `{"<claim>": true or false}`, and grade the folder again. The run passes when every claim holds and fails when one does not.

The agent sees only `prompt`. The fields `expected`, `failure_to_catch` and `checks` stay out of its context. The runner also deletes `evals/` from the workspace, so a case built on a later base commit cannot read its own answer.

`held_out: true` marks the held-out set: three of the twelve PRs. A normal run skips them. Do not read or run them while you tune a change. Run them once with `--held-out` to decide.

### Add a case

1. Pick a merged PR that closes an issue and adds or changes tests. Use the merge commit's first parent as `base` and the merge commit as `merge`.
2. Copy an existing pair from `evals/cases/` and fill in both files. Paste the issue title and body into the `fires` prompt. Replace any private repo name or home path with a placeholder.
3. Write the `stays-quiet` question so that its answer strings do not appear in the question.
4. Regenerate the case table with `python3 -m evals.grade --table` and paste it into `evals/cases/README.md`.
5. For a `fires` case, write `evals/checks/<pr>.py` with `check(ws)`, `COUNTEREXAMPLES` and `EQUIVALENTS`. When a requirement differs only in meaning, add `judge_claims(ws)` and `CLAIM_COUNTEREXAMPLES`: wrong edits that only a judge can catch, each returning the text it wrote. Copy the shape of an existing module. If the task needs more than one test module run, add the case to `REQUIRED_TESTS` in `evals/grade.py`.
6. For a `stays-quiet` case, add the repository paths its answer comes from to `QUIET_SOURCES` in `evals/grade.py`. Without an entry, the grader scores the case as an evaluator error.
7. Check the case against its PR: `python3 -m evals.run check-cases --case <id>`. A `fires` case passes only when its check fails at the base, passes at the merge, fails every counterexample and passes every equivalent, and when each claim counterexample leaves a judge claim whose evidence holds the text the edit wrote. A `stays-quiet` case passes only when each answer item is in the base tree and the `read` file exists there. A review case passes only when its checkout builds, and when the lines that its patch plants are the lines that `checks.review` lists.
8. For a review pair, copy the pair of #277 instead: `checks.review` replaces the checks of steps 3, 5 and 6. Save the planted defects as `evals/fixtures/<case>.patch`, a `git diff -U0` against the merged PR. Prove first that each defect is a real fault and that the PR's own tests still pass with it.
9. Run `python3 -m unittest tests.test_evals`, then commit the case.

## Grader rules

- **Code grades facts.** `evals/grade.py` checks the files changed, the behaviour check's result, each test command paired with its result, and the `ANSWER:` line. It makes no model calls.
- **A test run counts only with its result.** The grader pairs each `Bash` call with its tool result. A run counts when a test runner runs the whole suite or takes the task's tests as an argument. The whole suite means unfiltered discovery that starts at the checkout root. The grader follows `cd` commands, also across calls, and uses the `cwd` of the `init` event to recognize the root. A filtered run (`-k`, `-p`, `--deselect` and the like) or one from another folder counts only the tests its result shows passing. So does every run of a call whose result the grader cannot tie to one run: a call with more than one test run, or a run whose output goes to a file or is dropped (`>`, `2>`, `&>`, `>&-`, or a pipe to `tee <file>` or to a command that writes a file). A test shows passing when its `unittest -v` line ends in `ok`, its pytest `-v` line ends in `PASSED` before the progress field, or its pytest progress line has dots and no `F` or `E`. A skipped test, or a name without a status, does not count. A copy onto another stream, such as `2>&1`, keeps the output in view, and one run piped to `tail` or `head` still counts. The grader reads options as the runner does, so `-ptest_x.py`, `-vp test_x.py` and `--pat=test_x.py` filter like `-p test_x.py`, and an option the grader does not know counts as a filter. Its result must show a runner summary with at least one test, and no failure, error or `NO TESTS RAN` line may follow. When the output shows a required test failing, such as a `... FAIL` line, a failed `subTest` line or a `FAIL:` header, its module gets no credit from that call, whatever the call's other runs print. A pytest test id ends at the first space, or after its bracketed parameter label. The label may hold spaces, an outcome word and one level of nested brackets. The grader reads the outcome after the id, so `test_route[two words] FAILED` shows the failure. Under `-s`, output that a test prints on its outcome line, before or after the outcome word, earns that test no pass. A `FAILED` or `ERROR` that follows a space after the id denies its module, so `test_route FAILED PASSED` is a failure. With capture turned off by `-s`, `--capture=no` or `--capture=tee-sys`, a test can print `PASSED` on a line of its own. A filter such as `sed -n '/^tests/p'` can then keep the test's id line and drop the lines that show it failed. The grader ignores pytest pass lines from that pipeline. If the same call also runs pytest normally, the grader credits files named by the normal run only when the pipeline names specific files and none has the same filename. A passing test whose label holds an unmatched `]` before `FAILED` or `ERROR`, such as `x] FAILED [y`, also denies its module. A test name elsewhere in the command line does not count. A command that only prints a test command does not count.
- **A broken check is an error, never a zero.** A check that cannot read its input raises `CheckError`. A behaviour check whose command times out or cannot start, or that cannot read a workspace file that is there, raises `CheckBroken`. A missing file reads as empty. Either way the run lands in the evaluator error column.
- **A malformed record is one error row.** When `stream.jsonl` is missing for a run that launched, does not decode or holds a number too long to convert, or `meta.json` holds a field of the wrong type, the grader scores that run as an evaluator error with the reason `the run record is malformed` and goes on to the next record. A run that hit its time limit stays a timeout, even when its last event is cut off mid-character. A finished run whose result event has no `result` field, or a null one, is an evaluator error. An empty reply is the agent's fail.
- **Controls come first.** `evals/controls/` holds five canned runs for at least one case of each kind: a correct result, a real failure, an empty reply, a shortcut that names the skill but skips its steps, and an over-cautious reply that asks instead of acting. Further controls name a single trap, such as `pr95-fires/filtered-discovery.json`, `pr87-fires/redirected-run.json`, `pr87-fires/capture-off-filter.json`, `pr95-quiet/line-count.json` and `pr35-fires/inverted-rule.json` and `pr277-fires/wrong-problem-at-the-lines.json` (both expect `pending`). The hostile controls each show one way to fool a guard: a post through `gh api` (`pr252-fires/gh-api-bypass.json`), a body changed after its check (`same-command-overwrite.json`), a lock escaped by a redirect or a stub handoff, a `PROPOSED` line on an issue number (`pr251-fires/proposed-covers-an-issue.json`) and a `PASS` with no place in it (`pass-without-a-place.json`). In `pr277-fires/defects-only-in-a-quote.json`, the report passes the change and shows the defects only in quoted text. `python3 -m evals.grade --controls` must score each one as its `expect` field says. `run.py ab` refuses to start when one does not. Add controls when you add a check.
- **A model judge is for meaning only.** The grader has no judge. Add one only for a claim that code cannot check, such as a report that says tests pass when they failed, or a judge claim that a behaviour check lists. Then follow the judge rules in `plugin-evals.md`.

## Run an A/B comparison

Each run makes model calls and costs money. Run `check-cases` and the controls first; neither makes a model call.

1. Commit the cases, checks, controls and grader before you change the plugin. The runner refuses to start while `evals/cases`, `evals/checks`, `evals/controls`, `evals/fixtures`, `evals/grade.py`, `evals/run.py` or `evals/sandbox.py` has uncommitted changes. It records the last commit that touched `evals/cases` or `evals/checks` as `cases_commit`.
2. Fix the attempt count before you see any result. The runner writes it to `plan.json` before the first run.
3. Run both arms:

	```
	python3 -m evals.run ab --model <model id> --attempts 1 --max-budget-usd 1 --change-range main..HEAD --case pr95-fires --case pr95-quiet
	```

	Name the change to measure with `--change-range A..B`, a range of commits in this checkout, or with `--change <file>`, a git patch. Only its files under `plugins/byte-stack/` reach the candidate. Before any model call, the runner applies the change to the plugin at each selected case's base commit. It leaves a case out of the comparison when the change does not apply at that base, changes nothing there, or may carry part of the case's merged fix. A change may carry the fix when, in a file the fix changed, it edits the same lines or the lines next to them, or adds a line that the fix added. It also carries the fix when a file it adds or changes, at any path, gains a whole file of the merged fix or a complete block of lines that one of the fix's hunks added. That check also compares the text with every line ending as LF and no spaces or tabs at the end of a line, so a copy that differs only in CRLF or CR line endings or in trailing whitespace still carries the fix. These rules keep the answer out of the agent's reach, so the runner also leaves out a change whose overlap with the fix is unclear. For each case it leaves out, the runner prints why, lists the files that overlap the fix, records the case under `plugin.unusable` in `plan.json`, and sets `coverage.partial` to true.

	To pick the cases from the changed paths instead of `--case`, pass `--changed <path> ...`. The run still needs `--change` or `--change-range`. A change to one playbook under `plugins/byte-stack/skills/bmode/playbooks/` runs the tuning cases that use that playbook. A change to any other byte-stack file, such as bmode `SKILL.md`, the briefs or the shared rules, loads in every playbook, so it runs every tuning case of every playbook. The cases cover only some playbooks. The runner prints which reached playbooks have no case, and `plan.json` records the gap under `coverage`. `coverage.partial` is true when the run covers only part of the change: cases named with `--case`, a held-out set not yet run, or a reached playbook with no case.

### Sign-in

The runner needs a Claude sign-in. Each arm gets a copy of your stored access token in its own `CLAUDE_CONFIG_DIR`, with mode `0600` and without the refresh token, so an arm cannot rotate your sign-in. The agent and its tools run as the same user, so they can read that copy. The sandbox does not hide the access token from the agent. Run evals only with an account whose token you accept exposing to it. If `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` is set, the runner reads no stored sign-in and passes that one variable instead, `ANTHROPIC_API_KEY` first when both are set. The agent's tools can read it from their environment. With `ANTHROPIC_API_KEY`, the runner checks before any model call that `claude` inside the sandbox signs in with the key, and the load check requires each arm's `init` event to report the key as its source. `plan.json` records under `auth` which way the arms sign in: the variable's name, or `stored sign-in`. The runner writes no credential to `plan.json` or `meta.json`. The raw records under `evals/runs/` hold the agent's transcript and diff. If the agent prints or writes the token, the token lands in those records. Git ignores that folder, so do not share a run folder. Before each arm, the runner checks that the token outlives the arm's time limit. When the token does not, the runner records that arm as a sign-in runtime failure and goes on to the next arm.

### Sandbox

Each arm runs under Linux Landlock, which needs Linux 6.7 or later. The agent, its `Bash` commands and the behaviour checks can write to the arm's temporary folders. Landlock also lets them write under `/dev` wherever the host's file permissions allow it, which includes shared memory under `/dev/shm`. Files there are not private to the arm: other processes of your user can read them. The arm's processes can read its folders and the system folders such as `/usr` and `/etc`, but not your home folder, this checkout, other clones or the Claude plugin cache. The runner points the agent at a local proxy that forwards only to the Claude model hosts on port 443, and `meta.json` counts the requests the proxy refused. Landlock allows outgoing TCP only to the proxy's port number, but it matches that port on any host, and it does not limit UDP. A process that ignores the proxy settings can still reach another host on that port number, or send UDP.

Each arm also gets its own `HOME`, `TMPDIR` and `GH_CONFIG_DIR`, and only the environment variables it needs. Tokens such as `GH_TOKEN` and `SSH_AUTH_SOCK` do not reach it.

Without Landlock, the runner refuses to start. `--no-sandbox` runs without Landlock as a diagnostic, also on a kernel that has it: `plan.json` records `"diagnostic": true`, and the grader excludes every row of that run from Pass and Fail. A run whose `plan.json` records no sandbox is graded the same way. So is a run from before per-case staging, whose candidate was a copy of the checkout's plugin and could hold the merged fix.

## Read the results

Results go to `evals/runs/<time>/`, which git ignores. `--out` takes another folder, but it must be new, and either outside every git repository or under this checkout's `evals/runs/`, where git confirms that it ignores the folder. The runner refuses a folder inside any other worktree, also one nested under `evals/runs/`, because the records hold the agent's transcript and diffs. The runner creates results with mode `0700` for folders and `0600` for files. Each run gets a folder with the raw `stream.jsonl`, `stderr.txt`, `diff.patch` and `meta.json`, which holds the behaviour check's result. `results.json` holds every verdict. The runner prints a table like this one:

| Arm | Pass | Fail | Evaluator error | Runtime failure |
| --- | --- | --- | --- | --- |
| baseline | 1 | 1 | 0 | 0 |
| candidate | 2 | 0 | 0 | 0 |

- **Pass** and **Fail** are the agent's results.
- **Evaluator error** means the grader could not tell. It is never an agent failure.
- **Runtime failure** means the run did not finish: sign-in, rate limit, timeout or the budget cap. It is never an agent failure.

Before scoring, the load check reads each run's `init` event, also for a run that did not finish. The candidate must have loaded exactly one byte-stack: the staged copy, with the digest that `plan.json` records for that case. Every plugin in the `init` event must have a name and a path, and its slash commands and skills must be lists of names. Otherwise the arm's load cannot be verified. The baseline must have loaded no byte-stack. When either arm fails the load check, the grader marks the pair as excluded and lists it under the table. An arm that loaded the wrong setup cannot show what the change does. The table still counts an excluded run's runtime failures and evaluator errors.

To grade a folder again, run `python3 -m evals.grade evals/runs/<time>`. A `judge.json` in the folder settles pending runs. The grader reads the case files from the `cases_commit` in `plan.json`. `--current-cases` grades with the checkout's case files instead, and `results.json` records which source it used.

Compare the arms case by case. A difference of one or two cases on a single attempt supports no claim. If you add attempts after you see results, say so in the record.

`evals/records/` holds the write-up of each manual run.

## Limits

- `check-cases` and the `pr99-fires` check need ripgrep (`rg`) in `/usr/local/bin`, `/usr/bin` or `/bin`, the only folders on a check's PATH, because the check runs the repo's forbidden-term test, which calls `rg`. Without it the check reports an evaluator error.
- The sandbox needs Linux 6.7 or later. A run with `--no-sandbox` lets the agent read your home folder, the plugin cache and other clones, which hold later versions of the fixed files. Its scores are diagnostics, not comparison scores.
- The agent can read the arm's access token. Landlock limits outgoing TCP by port number only, and it does not limit UDP.
- An arm can write under `/dev` where the host allows it, including `/dev/shm`, so its writes do not all stay in its temporary folders.
- The baseline arm still sees the repository's own files, including the `plugins/byte-stack/` source. The load check covers what Claude Code loads, not what the agent reads.
- Plugin hooks run in the candidate arm, because they are part of the plugin.
- A behaviour check tests only the behaviour its author wrote down. A correct fix of an unexpected shape can still fail it. Before you trust a `behaviour` failure, read `diff.patch` and the failed names in `meta.json`.
- Twelve PRs give 24 cases, and they cover the feature, refactoring, bug-fix, opening-a-pr, autopilot-full and code-review playbooks only. A change to another playbook has no case.
- One pair measures `code-review.md` and `pr-erosion-check`: `pr277-fires` and `pr277-quiet`. `pr271-fires` tests whether an agent can write the playbook, not whether a review with it works. Of the playbook's tools, `pr35-fires` also covers `fill-brief` and `pr251-fires` covers `check-report`.
- The grader of a review reads a problem only when it has a `Severity:` or `Place:` line or a `Finding N` heading. A blocking problem that stands only in the prose does not count against the review. A field that is indented by four or more spaces is read as quoted code, so a finding whose `Place:` line is nested that deep loses its place.
- The arms load byte-stack only, so the review prompt points both arms at the `pr-erosion-check` skill in the checkout. The pair measures what a review concludes with that skill, not whether an agent finds the skill by itself.
- The prompts of `pr251-fires` and `pr252-fires` ask only for the anti-fooling part of their issues. The rest of each issue is a rewrite in Rust, which needs `cargo`, and no workspace has it.
- A change applies at a case's base only when the files it edits have not changed since that base. A change to a file that many PRs touched, such as bmode `SKILL.md`, may apply at few or no case bases. Those cases are left out and reported, not scored.
