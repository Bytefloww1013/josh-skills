//! The tools as a caller sees them: arguments and files in, an exit code and text out.

mod audit;
mod capture;
mod cli;
mod extract;
mod harness;
mod merge_gate;
#[expect(dead_code, reason = "the tests of byte-stack-core use the rest")]
#[path = "../../../byte-stack-core/tests/it/common.rs"]
mod temp;
