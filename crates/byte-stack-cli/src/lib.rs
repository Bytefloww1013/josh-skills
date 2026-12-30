#![doc = include_str!("../README.md")]

mod args;
mod context;
mod outcome;

mod assets;
mod audit;
mod capture;
mod check_claims;
mod check_report;
mod extract;
mod fill_brief;
mod init;
mod merge_gate;
mod pr_status;
mod run_dir_usage;
mod templates;

use std::ffi::OsString;
use std::io;
use std::process::ExitCode;

use byte_stack_core::proc::finish;
use byte_stack_core::safety::FixedError;

pub use context::{Context, Input};
pub use outcome::Outcome;

/// A tool's function: it reads the arguments after the tool's name.
type Tool = fn(&Context, &[String]) -> Outcome;

/// Every tool: its name, the name of the script that it replaces, and its function.
const TOOLS: [(&str, &str, Tool); 11] = [
    ("assets", "assets", assets::run),
    ("audit", "audit", audit::run),
    ("capture-playbook", "capture_playbook", capture::run),
    ("check-claims", "check_claims", check_claims::run),
    ("check-report", "check_report", check_report::run),
    ("extract-assets", "extract_assets", extract::run),
    ("fill-brief", "fill_brief", fill_brief::run),
    ("init", "init", init::run),
    ("merge-gate", "merge_gate", merge_gate::run),
    ("pr-review-status", "pr_review_status", pr_status::run),
    ("run-dir-usage", "run_dir_usage", run_dir_usage::run),
];

fn usage() -> String {
    let names: Vec<&str> = TOOLS.iter().map(|(name, ..)| *name).collect();
    format!(
        "usage: byte-stack <tool> [arguments]\n\nTools: {}\nRun byte-stack <tool> --help for a tool's usage.\n",
        names.join(", ")
    )
}

/// Runs one tool. The first argument is the tool's name.
///
/// # Examples
///
/// ```
/// use byte_stack_cli::{Context, run};
///
/// let context = Context::from_process()?;
/// let outcome = run(&context, vec!["--version".into()]);
/// assert_eq!(outcome.code, 0);
/// # Ok::<(), std::io::Error>(())
/// ```
#[must_use]
pub fn run(context: &Context, args: Vec<OsString>) -> Outcome {
    let words: Result<Vec<String>, OsString> =
        args.into_iter().map(OsString::into_string).collect();
    let Ok(words) = words else {
        return Outcome::failed(
            "byte-stack",
            &FixedError::new("an argument is not valid UTF-8"),
        );
    };
    match words.split_first() {
        None => Outcome::usage(&usage()),
        Some((flag, _)) if matches!(flag.as_str(), "-h" | "--help") => Outcome::printed(usage()),
        Some((flag, _)) if matches!(flag.as_str(), "-V" | "--version") => {
            Outcome::printed(format!("byte-stack {}\n", env!("CARGO_PKG_VERSION")))
        }
        Some((name, rest)) => TOOLS
            .iter()
            .find(|(tool, script, _)| name == tool || name == script)
            .map_or_else(
                || Outcome::usage(&format!("byte-stack: unknown tool\n{}", usage())),
                |(.., tool)| tool(context, rest),
            ),
    }
}

/// Runs the tool that this process was started for, and writes its output.
#[must_use = "return the process exit code from main"]
pub fn main() -> ExitCode {
    let outcome = match Context::from_process() {
        Ok(context) => run(&context, std::env::args_os().skip(1).collect()),
        Err(error) => Outcome::failed("byte-stack", &FixedError::from_io(&error)),
    };
    // The error stream can be closed too. Then nobody reads the text, and the exit code still answers.
    let _ = io::Write::write_all(&mut io::stderr().lock(), &outcome.err);
    let code = finish(
        &mut io::stdout().lock(),
        &mut io::stderr().lock(),
        &outcome.out,
        outcome.code,
    );
    ExitCode::from(u8::try_from(code).unwrap_or(2))
}
