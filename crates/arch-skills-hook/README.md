# arch-skills-hook

The hook that reminds an agent to run `pr-erosion-check` before it opens a pull request. It is not published. `scripts/stage-plugin-bins.sh` puts the program into `plugins/arch-skills/hooks/bin/`.

`Hook::run` takes one event as JSON and returns what to print:

- `detect` finds the pull requests that a tool call opens, with the shell reader of `byte-stack-core`.
- `state` remembers which commits a conversation was reminded about, so that Antigravity stops each one once.

On Claude Code the answer only adds context. On Antigravity the first call is denied, because Antigravity drops the text of an allowed call. The tests in `tests/it/` run the hook in process, and `plugins/arch-skills/hooks/test_pre_pr_reminder.py` runs the committed program.
