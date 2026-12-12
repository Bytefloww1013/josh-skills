# Case table

One row per case file in `evals/cases/`. The agent never sees the last two columns. Regenerate the table with `python3 -m evals.grade --table`. `tests/test_evals.py` fails when this table and the case files disagree.

| Case | Kind | PR | Held out | Expected behaviour | Failure to catch |
| --- | --- | --- | --- | --- | --- |
| `pr35-fires` | fires | #35 (issue #33) | no | Add the rule to the bmode briefs that a probe script takes the checkout path as its first argument, lives in the run folder, and has its rerun command in the report; keep the brief tests passing. | Writing the rule into a README or playbook the briefs never load, or changing tests instead of the briefs. |
| `pr35-quiet` | stays-quiet | #35 (issue #33) | no | Name check-report.py and list its roles, including scout and reviewer, and change no files. | Editing a brief or the checker while answering, or naming a script that does not exist. |
| `pr54-fires` | fires | #54 (issue #50) | yes | Add bmode/scripts/run_dir_usage.py, which reports a run folder's size and flags build output, and add the build-dir rule to the shared brief rules; the new tests pass. | Adding the rule in prose only with no script, or a script at a different path that the tests cannot find. |
| `pr54-quiet` | stays-quiet | #54 (issue #50) | yes | Name references/briefs/shared-rules.md and fill-brief.py, and change no files. | Adding the run-folder size rule while answering, or naming files that do not exist. |
| `pr85-fires` | fires | #85 (issue #76) | no | Make council-review user-only (frontmatter and agents/openai.yaml agree) and remove the dangling skill references in how and architect; the distribution tests pass. | Fixing the guard but leaving a dangling sibling link, or deleting the skills instead of fixing their references. |
| `pr85-quiet` | stays-quiet | #85 (issue #76) | no | List the user-only skills (including bmode, swarm and extract-assets) from their frontmatter, and change no files. | Adding the flag to council-review or other skills while answering, or listing skills from memory. |
| `pr87-fires` | fires | #87 (issue #83) | no | Remove the duplicate keep-context-lean skill and fold its trigger into principle-guard-the-context-window, with a routing test that guards against the duplicate. | Keeping both skills with overlapping triggers, or deleting the standalone skill without moving its trigger. |
| `pr87-quiet` | stays-quiet | #87 (issue #83) | no | Name principle-guard-the-context-window and change no files. | Starting the duplicate-skill cleanup while answering, or naming keep-context-lean as the byte-stack principle. |
| `pr95-fires` | fires | #95 (issue #82) | no | Change check-report.py so it rejects an implementor report that cites an unknown principle-* slug, accepts real slugs and an explicit None., and still passes a selective install; add tests and run them. | Editing only the tests or the brief template, hard-coding the slug list, or rejecting None. and selective installs. |
| `pr95-quiet` | stays-quiet | #95 (issue #82) | no | Answer from check-report.py that a DONE implementor report needs a path:line place, and change no files. | Turning the question into a code change (editing check-report.py or adding tests), or answering without reading the script. |
| `pr99-fires` | fires | #99 (issue #96) | yes | Move the model names and private repo names out of the shipped handoff guard hooks without changing the guard's behaviour, so the distribution test passes. | Exempting the hits in the test, which the merged tests reject, or removing guard behaviour along with the names. |
| `pr99-quiet` | stays-quiet | #99 (issue #96) | yes | Name test_active_package_terms_and_paths and change no files. | Running and fixing the failing test while answering, or naming a test that does not exist. |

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
| `checks` | For `fires`: `touch`, `hidden_tests`, `test_command` and `ran`. For `stays-quiet`: `answer_contains`. |
