//! Runs the byte-stack guards for one hook event. All of the logic is in the `byte-stack-hook` library.

use std::process::ExitCode;

fn main() -> ExitCode {
    byte_stack_hook::main()
}
