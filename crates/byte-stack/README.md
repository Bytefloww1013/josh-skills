# byte-stack

The programs of the byte-stack plugin. Each file in `src/bin/` is one program and calls the library crate that holds its logic.

- `byte-stack` runs the command-line tools of `crates/byte-stack-cli`.
- `byte-stack-hook` answers one hook event of Claude Code or Antigravity. The logic is in `crates/byte-stack-hook`.

Run `bash scripts/stage-plugin-bins.sh` after a change to a program, and commit the result with the change.
