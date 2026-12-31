"""The one command with which tests build the programs of this checkout.

`cargo build` and `cargo test` each make their own version of a program, because the tests turn on a feature of
byte-stack-core. Each command puts its version at the same path in target/debug, so in turns they would replace a program
that another check is running. This command makes the same version as the `cargo test` in scripts/verify.sh, so a program
that was built once stays.
"""
BUILD = ("cargo", "test", "--locked", "--no-run", "--quiet", "--message-format=json")
