//! Writes a playbook or workflow that a payload describes, and checks one that exists.

use std::fmt::Write;
use std::path::{Path, PathBuf};

use byte_stack_core::assets::{
    Kind, WriteStatus, inspect_file, parse_frontmatter, plan_write, render_playbook, unified_diff,
    validate_key, validate_payload, validate_playbook_text,
};
use byte_stack_core::fs_safe::{AssetWrite, check_regular, checked, write_asset};
use byte_stack_core::rx::unix_line_ends;
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use crate::args::{Args, Spec, Stop};
use crate::context::{Context, read_file, read_text, reason};
use crate::outcome::{Outcome, plain_json};

const HELP: &str = include_str!("help/capture_playbook.txt");

/// The payload's JSON Schema, from the bmode skill that is installed beside the program.
const SCHEMA: &str = "references/capture-payload.schema.json";

const ROOT: &str = ".byte-stack";

const WRITE: Spec = Spec {
    flags: &["--stdin", "--dry-run", "--update", "--force", "--json"],
    values: &["--payload", "--cwd"],
    lists: &[],
};

const VALIDATE: Spec = Spec {
    flags: &["--json"],
    values: &["--kind"],
    lists: &[],
};

/// How a capture may treat an existing file.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct Mode {
    /// Only plan the write.
    pub(crate) dry_run: bool,
    /// Replace an unchanged file that an earlier capture wrote.
    pub(crate) update: bool,
    /// Replace any file.
    pub(crate) force: bool,
}

/// What a capture did, or would do.
#[derive(Clone, Debug)]
pub(crate) struct Captured {
    pub(crate) status: WriteStatus,
    pub(crate) reason: &'static str,
    pub(crate) diff: String,
    pub(crate) path: PathBuf,
    pub(crate) relative: String,
}

/// Why a capture has no plan.
#[derive(Clone, Debug)]
pub(crate) enum CaptureError {
    /// The payload breaks these rules.
    Invalid(Vec<FixedError>),
    /// The place can't be used.
    Failed(FixedError),
}

impl From<FixedError> for CaptureError {
    fn from(error: FixedError) -> Self {
        Self::Failed(error)
    }
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let Some((command, rest)) = args.split_first() else {
        return Stop::Usage.outcome("capture-playbook", HELP);
    };
    let tool = format!("capture-playbook {command}");
    let answer = match command.as_str() {
        "write" => write(context, rest),
        "validate" => validate(context, rest),
        "schema" => Spec::default()
            .parse(rest, false)
            .and_then(|args| args.no_words())
            .map(|()| schema(context)),
        "-h" | "--help" => Err(Stop::Help),
        _ => return Stop::Usage.outcome("capture-playbook", HELP),
    };
    match answer {
        Ok(Ok(outcome)) => outcome,
        Ok(Err(error)) => Outcome::failed(&tool, &error),
        Err(stop) => stop.outcome(&tool, HELP),
    }
}

fn schema(context: &Context) -> Result<Outcome, FixedError> {
    read_file(&context.bmode()?.join(SCHEMA)).map(Outcome::printed)
}

/// The path of an asset from the repository's root.
fn relative(kind: Kind, parts: &[&str]) -> String {
    format!("{ROOT}/{}/{}", kind.as_str(), parts.join("/"))
}

/// Plans a capture in the repository around `cwd`, and writes it unless `mode` or the plan says not to.
pub(crate) fn capture(
    context: &Context,
    cwd: &Path,
    payload: &Value,
    mode: Mode,
) -> Result<Captured, CaptureError> {
    let problems = validate_payload(payload);
    if !problems.is_empty() {
        return Err(CaptureError::Invalid(problems));
    }
    let field = |name: &str| payload.get(name).and_then(Value::as_str);
    let (Some(kind), Some(key)) = (field("kind").and_then(Kind::parse), field("key")) else {
        return Err(FixedError::new("the payload has no kind or key").into());
    };
    let repo = context
        .git()
        .checkout(cwd)
        .map_err(|error| error.fixed())?
        .ok_or(FixedError::new("run capture inside a Git worktree"))?;
    let key_parts = validate_key(kind, key)?;
    let relative = relative(kind, &key_parts);
    let mut parts = vec![ROOT, kind.as_str()];
    parts.extend(key_parts);
    let path = checked(&repo, &parts).map_err(|error| reason(&error))?;
    check_regular(&path).map_err(|error| reason(&error))?;
    let existing = path.exists().then(|| read_file(&path)).transpose()?;
    let existing_text = existing
        .clone()
        .map(String::from_utf8)
        .transpose()
        .map_err(|_error| crate::context::NOT_UTF8)?
        .map(unix_line_ends);

    let rendered = render_playbook(payload)?;
    let faults = validate_playbook_text(&rendered, Some(kind), Some(key));
    if !faults.is_empty() {
        return Err(CaptureError::Invalid(faults));
    }
    let plan = plan_write(
        existing_text.as_deref(),
        &rendered,
        &relative,
        mode.update,
        mode.force,
    );
    let mut captured = Captured {
        status: plan.status,
        reason: plan.reason,
        diff: plan.diff,
        path,
        relative,
    };
    if mode.dry_run || !captured.status.writes() {
        return Ok(captured);
    }
    let write = AssetWrite {
        content: rendered.as_bytes(),
        expected: existing.as_deref(),
        executable: false,
    };
    let written = write_asset(&context.fs, &repo, &parts, write, |staged| {
        inspect_file(staged, kind).map(drop)
    });
    if let Err(error) = written {
        if !error.is_changed() {
            return Err(reason(&error).into());
        }
        captured.after_change(error.current(), &rendered);
    }
    Ok(captured)
}

impl Captured {
    /// Another program changed the file between the plan and the write.
    fn after_change(&mut self, current: Option<&[u8]>, rendered: &str) {
        let current =
            current.map(|bytes| unix_line_ends(String::from_utf8_lossy(bytes).into_owned()));
        if current.as_deref() == Some(rendered) {
            self.status = WriteStatus::Unchanged;
            self.reason = "already up to date";
            self.diff = String::new();
            return;
        }
        let from = match current {
            Some(_) => format!("a/{}", self.relative),
            None => "/dev/null".to_owned(),
        };
        self.diff = unified_diff(
            current.as_deref().unwrap_or_default(),
            rendered,
            &from,
            &format!("b/{}", self.relative),
        );
        self.status = WriteStatus::Conflict;
        self.reason = "target modified concurrently after preflight";
    }
}

fn read_payload(context: &Context, args: &Args) -> Result<Value, FixedError> {
    let raw = match args.value("--payload") {
        Some(path) => read_file(&context.path(path))?,
        None => context.stdin()?,
    };
    // A payload that is no JSON is an invalid payload, so the empty value goes on to the payload rules.
    Ok(serde_json::from_slice(&raw).unwrap_or(Value::Null))
}

fn write(context: &Context, args: &[String]) -> Result<Result<Outcome, FixedError>, Stop> {
    let args = WRITE.parse(args, false)?;
    args.no_words()?;
    if args.has("--payload") == args.has("--stdin") {
        return Err(Stop::Usage);
    }
    let payload = match read_payload(context, &args) {
        Ok(payload) => payload,
        Err(error) => return Ok(Err(error)),
    };
    let mode = Mode {
        dry_run: args.has("--dry-run"),
        update: args.has("--update"),
        force: args.has("--force"),
    };
    let cwd = context.path(args.value("--cwd").unwrap_or("."));
    let captured = match capture(context, &cwd, &payload, mode) {
        Ok(captured) => captured,
        Err(CaptureError::Failed(error)) => return Ok(Err(error)),
        Err(CaptureError::Invalid(problems)) => {
            return Ok(Ok(invalid(&problems, args.has("--json"))));
        }
    };
    let text = if args.has("--json") {
        plain_json(&json!({
            "status": captured.status.as_str(),
            "dry_run": mode.dry_run,
            "path": captured.path.to_string_lossy(),
            "relative_path": captured.relative,
            "kind": payload["kind"],
            "key": payload["key"],
            "reason": captured.reason,
            "diff": captured.diff,
        })) + "\n"
    } else {
        let prefix = if mode.dry_run { "dry-run " } else { "" };
        let mut text = format!(
            "{prefix}{}: {} ({})\n{}",
            captured.status.as_str(),
            captured.relative,
            captured.reason,
            captured.diff
        );
        if !text.ends_with('\n') {
            text.push('\n');
        }
        text
    };
    Ok(Ok(
        Outcome::printed(text).with_code(captured.status.exit_code())
    ))
}

fn messages(problems: &[FixedError]) -> Vec<&str> {
    problems.iter().map(FixedError::message).collect()
}

fn invalid(problems: &[FixedError], as_json: bool) -> Outcome {
    if as_json {
        let report = json!({"status": "invalid", "errors": messages(problems)});
        return Outcome::printed(plain_json(&report) + "\n").with_code(1);
    }
    let mut text = String::new();
    for problem in problems {
        let _ = writeln!(text, "payload error: {problem}");
    }
    Outcome::default().with_code(1).with_err(text)
}

/// The kind and key that a path below `.byte-stack/` stands for.
fn expected(path: &Path, given: Option<Kind>) -> (Option<Kind>, Option<String>) {
    let capturable = |name: &str| {
        Kind::parse(name).filter(|kind| matches!(kind, Kind::Playbooks | Kind::Workflows))
    };
    let parts: Vec<String> = path
        .iter()
        .map(|part| part.to_string_lossy().into_owned())
        .collect();
    if let Some(at) = parts.iter().position(|part| part == ROOT)
        && let Some(kind) = parts.get(at + 1).and_then(|name| capturable(name))
    {
        let key = parts[at + 2..].join("/");
        return (given.or(Some(kind)), (!key.is_empty()).then_some(key));
    }
    let parent = parts.len().checked_sub(2).map(|at| parts[at].as_str());
    (given.or_else(|| parent.and_then(capturable)), None)
}

fn read_asset(path: &Path) -> Result<String, FixedError> {
    let is_inside = |place: &Path| place.iter().any(|part| part == ROOT);
    let has_link = path
        .ancestors()
        .enumerate()
        .any(|(at, place)| (at == 0 || is_inside(place)) && place.is_symlink());
    if has_link {
        return Err(FixedError::new("symlink in asset path"));
    }
    check_regular(path).map_err(|error| reason(&error))?;
    read_text(path)
}

fn validate(context: &Context, args: &[String]) -> Result<Result<Outcome, FixedError>, Stop> {
    let args = VALIDATE.parse(args, false)?;
    let [given] = args.exactly()?;
    let kind = match args.value("--kind") {
        None => None,
        Some("playbooks") => Some(Kind::Playbooks),
        Some("workflows") => Some(Kind::Workflows),
        Some(_) => return Err(Stop::Usage),
    };
    let path = context.path(given);
    let text = match read_asset(&path) {
        Ok(text) => text,
        Err(error) => return Ok(Err(error)),
    };
    let (kind, key) = expected(&path, kind);
    let mut problems = validate_playbook_text(&text, kind, key.as_deref());
    if problems.is_empty() {
        let kind = kind.or_else(|| {
            let found = parse_frontmatter(&text).ok()?;
            Kind::parse(found.meta.get("kind")?)
        });
        if let Err(error) = inspect_file(&path, kind.unwrap_or(Kind::Playbooks)) {
            problems.push(reason(&error));
        }
    }
    let code = i32::from(!problems.is_empty());
    if args.has("--json") {
        let report = json!({"valid": code == 0, "path": given, "errors": messages(&problems)});
        return Ok(Ok(
            Outcome::printed(plain_json(&report) + "\n").with_code(code)
        ));
    }
    if problems.is_empty() {
        return Ok(Ok(Outcome::printed(format!("VALID: {given}\n"))));
    }
    let mut text = String::new();
    for problem in &problems {
        let _ = writeln!(text, "- {problem}");
    }
    text.push_str("INVALID\n");
    Ok(Ok(Outcome::default().with_code(1).with_err(text)))
}
