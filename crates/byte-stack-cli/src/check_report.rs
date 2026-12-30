//! Checks a delegate's report against the template of its role.

use std::collections::BTreeSet;
use std::fmt::Write;
use std::io::ErrorKind;

use byte_stack_core::claims::refuter_problems;
use byte_stack_core::report::{ReportSpec, check_report, summary_block};
use byte_stack_core::rx::lines;
use byte_stack_core::safety::FixedError;

use crate::args::{Spec, Stop};
use crate::context::{Context, read_text};
use crate::outcome::Outcome;
use crate::templates;

const TOOL: &str = "check-report";
const HELP: &str = include_str!("help/check_report.txt");

const SPEC: Spec = Spec {
    flags: &[],
    values: &["--summary"],
    lists: &[],
};

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let args = match SPEC.parse(args, false) {
        Ok(args) => args,
        Err(stop) => return stop.outcome(TOOL, HELP),
    };
    let answer = match (args.value("--summary"), args.words.as_slice()) {
        (Some(report), []) => summary(context, report),
        (None, [role, report]) => match templates::names(context) {
            Ok(names) if !names.contains(role) => return Stop::Usage.outcome(TOOL, HELP),
            Ok(_) => check(context, role, report),
            Err(error) => Err(error),
        },
        _ => return Stop::Usage.outcome(TOOL, HELP),
    };
    answer.unwrap_or_else(|error| Outcome::failed(TOOL, &error))
}

fn read_report(context: &Context, path: &str) -> Result<String, FixedError> {
    read_text(&context.path(path))
        .map_err(|error| FixedError::new("the report can't be read: ").joined(&error))
}

fn summary(context: &Context, path: &str) -> Result<Outcome, FixedError> {
    let report = read_report(context, path)?;
    let report = lines(&report);
    Ok(match summary_block(&report) {
        Ok(block) => Outcome::printed(report[block.first - 1..block.last].join("\n") + "\n"),
        Err(problem) => Outcome::printed(format!("{TOOL}: {problem}\n")).with_code(1),
    })
}

/// The principles that bmode bundles as reference cards. A copy of bmode without the folder has none.
fn installed_principles(context: &Context) -> Result<BTreeSet<String>, FixedError> {
    let cards = match context.bmode()?.join("references/principles").read_dir() {
        Ok(cards) => cards,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(BTreeSet::new()),
        Err(error) => return Err(FixedError::from_io(&error)),
    };
    Ok(cards
        .filter_map(Result::ok)
        .filter(|entry| entry.path().is_file())
        .filter_map(|entry| entry.file_name().into_string().ok())
        .filter_map(|name| name.strip_suffix(".md").map(str::to_owned))
        .filter(|name| name.starts_with("principle-"))
        .collect())
}

fn check(context: &Context, role: &str, path: &str) -> Result<Outcome, FixedError> {
    let report = read_report(context, path)?;
    let spec = match ReportSpec::parse(&templates::text(context, role)?) {
        Ok(spec) => spec,
        Err(problem) => {
            let text = format!("{role}: {problem}\n");
            return Ok(Outcome::default().with_code(1).with_err(text));
        }
    };
    let mut problems = check_report(role, &report, &spec, &installed_principles(context)?);
    if role == "claims-refuter" {
        problems.extend(refuter_problems(&report).iter().map(ToString::to_string));
    }
    let mut text = String::new();
    for problem in &problems {
        let _ = writeln!(text, "- {problem}");
    }
    text.push_str(if problems.is_empty() {
        "PASS\n"
    } else {
        "FAIL\n"
    });
    Ok(Outcome::printed(text).with_code(i32::from(!problems.is_empty())))
}
