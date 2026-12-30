# byte-stack-hook

The guards that run when Claude Code or Antigravity calls the byte-stack hook. It is not published. `crates/byte-stack` builds the program, and this crate holds the logic.

`Hook::run` takes one event as JSON and returns what to print and the exit code. Start with the module that owns the rule you need:

- `handoff`, `window`, `transcript`, `allow` and `state` ask for a handoff before the compaction, and limit the tools until it is saved.
- `output` limits how much of a Bash result or a Read reaches the model.
- `drift` compares the loaded plugin with the installed one, and stops a pinned cache path from reaching a script.
- `claims` checks the facts in a GitHub post before `gh` sends it.
- `settings` finds the switches that turn a guard off, and ignores the ones that a project sets.

The tests in `tests/it/` send events to `Hook::run` with a temporary home folder and project.
