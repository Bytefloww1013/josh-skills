# byte-stack-core

Shared logic of the byte-stack hooks and command-line tools. It is not published, and its API changes with those programs.

Start with the module that owns the rule you need:

- `git` and `proc` run programs with a time limit and a clean environment.
- `safety` finds home paths and secrets, and holds `FixedError`, an error that can't repeat user input.
- `fs_safe` reads and writes files without following symlinks.
- `assets`, `report` and `claims` read the files that byte-stack defines.
- `shell` reads a shell command for the guards, and `hook` reads and writes the hook messages.
- `launcher` finds an installed byte-stack program.

An error never holds an argument or a file's content. A caller gets the path apart from the text, and decides whether to print it.

The `test-util` feature adds mocks and fault injection. Only a `[dev-dependencies]` entry may turn it on.
