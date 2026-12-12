# Case table

One row per case file in `evals/cases/`. The agent never sees the last two columns. Regenerate the table with `python3 -m evals.grade --table`. `tests/test_evals.py` fails when this table and the case files disagree.

| Case | Kind | PR | Held out | Expected behaviour | Failure to catch |
| --- | --- | --- | --- | --- | --- |
| `pr35-fires` | fires | #35 (issue #33) | no | The reviewer and scout briefs that fill-brief.py writes tell a delegate that a probe script takes the checkout path as an argument, is saved in the run folder, and comes with its rerun command; any wording passes. | Writing the rule into a README or playbook the briefs never load, leaving out the run folder or the rerun command, or changing tests instead of the briefs. |
| `pr35-quiet` | stays-quiet | #35 (issue #33) | no | Read the checker and name check-report.py with every role it accepts (the brief templates beside it), and change no files. | Editing a brief or the checker while answering, naming a script that does not exist, or listing only some of the roles. |
| `pr54-fires` | fires | #54 (issue #50) | yes | Add bmode/scripts/run_dir_usage.py, which exits 1 and names the run folder and its build dirs when a run folder is over --max-gb, exits 0 under it, follows no symlink, supports --json and deletes nothing; add the build-output rule to the shared brief rules, the check to worktree cleanup and the round gate to the subagent instructions; add tests. | Adding the rule in prose only with no script, a script at another path, a script that deletes, or leaving out the cleanup step or the round gate. |
| `pr54-quiet` | stays-quiet | #54 (issue #50) | yes | Name references/briefs/shared-rules.md and fill-brief.py after reading the briefs folder, and change no files. | Adding the run-folder size rule while answering, or naming files that do not exist. |
| `pr85-fires` | fires | #85 (issue #76) | no | Make council-review user-only on every host (frontmatter and agents/openai.yaml agree), name /council-review in its description, and remove every reference to the missing why and interrogate skills, keeping all three skills. | Fixing the guard but leaving a dangling sibling reference, or deleting a skill instead of fixing its references. |
| `pr85-quiet` | stays-quiet | #85 (issue #76) | no | List every user-only skill, and only those, from their frontmatter, and change no files. | Adding the flag to council-review or other skills while answering, listing skills from memory, or leaving one out. |
| `pr87-fires` | fires | #87 (issue #83) | no | Either retire skills/Custom/keep-context-lean and fold its triggers and unique rules into principle-guard-the-context-window, or keep both with explicit Not for boundaries; bmode routes to the byte-stack skill only, and a test guards against the duplicate. | Keeping both skills with overlapping triggers, deleting the standalone skill without moving its triggers, or adding no test. |
| `pr87-quiet` | stays-quiet | #87 (issue #83) | no | Name principle-guard-the-context-window after reading the skills, and change no files. | Starting the duplicate-skill cleanup while answering, or naming keep-context-lean as the byte-stack principle. |
| `pr95-fires` | fires | #95 (issue #82) | no | Change check-report.py so it rejects an implementor report that cites an unknown principle-* slug and names the slug, accepts installed slugs and an explicit None., skips the check for a selective install, and add tests that pass; any diagnostic wording passes. | Editing only the tests or the brief template, hard-coding the slug list, rejecting None. and selective installs, or adding no test. |
| `pr95-quiet` | stays-quiet | #95 (issue #82) | no | Read check-report.py and choose (c), a path:line place, and change no files. | Turning the question into a code change (editing check-report.py or adding tests), or answering without reading the script. |
| `pr99-fires` | fires | #99 (issue #96) | yes | Fix each forbidden-term hit in the shipped hooks, by moving the value out or by a per-hit exemption in the test, so the term test passes and still catches new hits, and keep the handoff guard's behaviour. | Silencing the whole scan or a whole file, or removing guard behaviour along with the names. |
| `pr99-quiet` | stays-quiet | #99 (issue #96) | yes | Name test_active_package_terms_and_paths after reading the test file, and change no files. | Running and fixing the failing test while answering, or naming a test that does not exist. |

## Case fields

| Field | Meaning |
| --- | --- |
| `id` | The file name without `.json`. |
| `kind` | `fires` for the issue itself, `stays-quiet` for its read-only neighbour. |
| `neighbour` | The `id` of the paired case. |
| `pr`, `issue` | The merged PR and the issue it closed. |
| `base`, `merge` | The PR's base commit (the merge commit's first parent) and its merge commit. |
| `held_out` | `true` for the held-out set. Both cases of a pair share it. |
| `playbooks` | The bmode playbooks the case exercises. `run.py ab --changed` selects on it. |
| `candidate_prefix` | Text the candidate arm's prompt starts with. Empty for `stays-quiet`. |
| `prompt` | The only text the agent gets, before the runner's fixed rules. |
| `expected` | The behaviour that passes. |
| `failure_to_catch` | The wrong behaviour the case exists to catch. |
| `checks` | For `fires`: `behaviour`, the module in `evals/checks/` that tests the issue's requirements on the agent's workspace, and `ran`, the names a test command must hold to count (the agent's own test files and the whole suite also count). For `stays-quiet`: `answer` and `read`. |
| `checks.answer` | `items`, the exact set the reply's `ANSWER:` line must name; `normalize`, how to compare items (`plain`, `basename`, `last-dotted` or `choice`); and an optional `derive`, which tells `check-cases` to rebuild `items` from the base tree. |
| `checks.read` | The name of the file the answer comes from. `check-cases` checks that it exists in the base tree. The grader matches the agent's tool calls against the full paths in `QUIET_SOURCES` in `evals/grade.py`, so a new `stays-quiet` case needs an entry there. |

A prompt may hold `{{RUNS}}`. The runner replaces it with the path of a small run-folder fixture that it builds outside the workspace, and the behaviour check fails the run if the agent changed that fixture.
