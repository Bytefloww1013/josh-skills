//! Checks the claims file of a post before the post goes out.

use std::fmt::Write;
use std::path::{Path, PathBuf};
use std::time::Duration;

use byte_stack_core::claims::{CHECK_BUDGET, CheckInput, ClaimsChecker, Post, judgements};
use byte_stack_core::json::{Layout, Style, dumps};
use byte_stack_core::safety::FixedError;
use serde_json::Value;

use crate::args::{Args, Spec, Stop};
use crate::context::{Context, read_text};
use crate::outcome::Outcome;

const TOOL: &str = "check_claims";
const HELP: &str = include_str!("help/check_claims.txt");

/// The most problems that the text output lists.
const SHOWN: usize = 1000;

const SPEC: Spec = Spec {
    flags: &["--json", "--judgements"],
    values: &["--repo", "--title", "--claims", "--verdicts", "--budget"],
    lists: &[],
};

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let parsed = SPEC.parse(args, false).and_then(|args| {
        let [body] = args.exactly()?;
        Ok((body.to_owned(), budget(&args)?, args))
    });
    match parsed {
        Ok((body, budget, args)) => check(context, &body, budget, &args)
            .unwrap_or_else(|error| Outcome::failed(TOOL, &error)),
        Err(stop) => stop.outcome(TOOL, HELP),
    }
}

fn budget(args: &Args) -> Result<Duration, Stop> {
    let Some(given) = args.value("--budget") else {
        return Ok(CHECK_BUDGET);
    };
    let seconds: f64 = given.trim().parse().map_err(|_error| Stop::Usage)?;
    Duration::try_from_secs_f64(seconds).map_err(|_error| Stop::Usage)
}

fn json(value: &Value) -> String {
    let style = Style {
        layout: Layout::Indented,
        sort_keys: false,
        unicode: true,
    };
    dumps(value, style) + "\n"
}

fn check(
    context: &Context,
    body: &str,
    budget: Duration,
    args: &Args,
) -> Result<Outcome, FixedError> {
    let beside = |option: &str, suffix: &str| -> PathBuf {
        let given = args.value(option).filter(|given| !given.is_empty());
        context.path(&given.map_or_else(|| format!("{body}{suffix}"), str::to_owned))
    };
    let body_path = context.path(body);
    let claims_path = beside("--claims", ".claims");
    let verdicts_path = beside("--verdicts", ".refuter.md");
    let text =
        read_text(&body_path).map_err(|_error| FixedError::new("can't read the body file"))?;
    let claims =
        read_text(&claims_path).map_err(|_error| FixedError::new("can't read the claims file"))?;
    let post = Post {
        title: args.value("--title").unwrap_or_default(),
        body: &text,
    };
    if args.has("--judgements") {
        return Ok(Outcome::printed(json(&judgements(post, &claims))));
    }
    // Without a readable report, each JUDGEMENT line fails and says that it needs one.
    let verdicts = read_text(&verdicts_path).ok();
    let checker = ClaimsChecker::new(context.runner.clone(), &context.env).with_budget(budget);
    let root = checker.repo_root(&context.path(args.value("--repo").unwrap_or(".")));
    let files: [&Path; 3] = [&body_path, &claims_path, &verdicts_path];
    let input = CheckInput {
        post,
        claims: &claims,
        verdicts: verdicts.as_deref(),
        files: &files,
    };
    let result = checker.check(input, &root);
    let text = if args.has("--json") {
        json(&result.to_json())
    } else {
        let mut text = String::new();
        for line in result.describe(SHOWN) {
            let _ = writeln!(text, "- {line}");
        }
        text + if result.is_ok() { "PASS\n" } else { "FAIL\n" }
    };
    Ok(Outcome::printed(text).with_code(i32::from(!result.is_ok())))
}
