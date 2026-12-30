# byte-stack-cli

The command-line tools of the byte-stack skills, as subcommands of the `byte-stack` program. It is not published.

`byte-stack <tool> --help` prints a tool's usage. Each tool also answers to the name of the Python script that it
replaces, such as `capture_playbook`.

- `args` reads a command line. Its errors are fixed text, so they never repeat an argument.
- `context` holds what a tool gets from outside: the environment, the folder, standard input, and the ways to run programs
  and write files. A test passes its own.
- `outcome` holds what a tool gives back: its output and its exit code. Only `main` writes to the real streams.
- Every other module is one tool. The rules that a hook also needs are in `byte-stack-core`.

An exit code of 2 always means that the tool could not answer: a wrong argument, a file that can't be read, or a failed
program.
