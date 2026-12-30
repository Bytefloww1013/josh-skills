//! The tools as a caller sees them: arguments and files in, an exit code and text out.

mod audit;
mod capture;
mod cli;
mod extract;
mod harness;
mod merge_gate;
#[path = "../../../byte-stack-core/tests/it/common.rs"]
mod temp;
