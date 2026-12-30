//! Fills a delegate brief from its template.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write;
use std::fs;
use std::path::PathBuf;

use byte_stack_core::assets::{Hosts, expand_playbook, parse_frontmatter};
use byte_stack_core::rx::strip;
use byte_stack_core::safety::{FixedError, has_secret};
use serde_json::{Map, Value, json};

use crate::args::{Args, Spec, Stop};
use crate::context::{Context, read_text, reason};
use crate::outcome::{Outcome, plain_json};
use crate::templates;

const TOOL: &str = "fill-brief";
const HELP: &str = include_str!("help/fill_brief.txt");

const SPEC: Spec = Spec {
    flags: &[],
    // Older callers still pass --provider. It has no effect.
    values: &["--keys", "--values", "--set", "--out", "--provider"],
    lists: &[],
};

/// Values that the tool works out itself, so `--keys` leaves them out.
const OWN_KEYS: [&str; 2] = ["CODEGRAPH_LINE", "PLAYBOOK_TEXT"];

const DEFAULTS: [(&str, &str); 4] = [
    ("READ_CAP", "40"),
    ("START", "new"),
    ("CARRY_DIR", "none"),
    (
        "CODEGRAPH_LINE",
        "Use the checkout's available search tools.",
    ),
];

/// What each placeholder takes.
const KEYS: [(&str, &str); 31] = [
    ("TASK_ID", "short unique task ID"),
    (
        "RUN_DIR",
        "absolute path: a task-specific scratch directory",
    ),
    (
        "REPO_ROOT",
        "absolute checkout path the delegate works in (required for a reviewer; default for the rest: the current checkout)",
    ),
    (
        "READ_CAP",
        "files beyond those the task names (default 40; raise it for a wide diff)",
    ),
    (
        "CONSUMER",
        "who reads the scout report: implementor, reviewer or coordinator",
    ),
    (
        "QUESTIONS",
        "numbered questions, each answerable with a path and lines (JSON list = one per line)",
    ),
    (
        "START_AREAS",
        "known folders, files or symbols, or 'unknown'",
    ),
    (
        "BASE",
        "base SHA of the change (base commit at review time)",
    ),
    ("HEAD", "head SHA of the change, never a branch name"),
    (
        "GOAL",
        "what the change is for, in one or two sentences. Omit implementor persuasion and self-assessment.",
    ),
    ("ISSUE", "#N and its title, or 'none'"),
    ("ISSUE_NUMBER", "the issue number, or none"),
    (
        "BRANCH",
        "branch named by the branch rule in the target repository",
    ),
    (
        "BASE_SHA",
        "base commit for the work (default: checkout HEAD)",
    ),
    (
        "START",
        "new, or continue for a fix pass or a retry on a branch that exists",
    ),
    (
        "EXPECTED_HEAD",
        "BASE_SHA for new work; for continue, the branch head the coordinator last checked",
    ),
    (
        "CARRY_DIR",
        "absolute folder of git-ignored files saved from the last worktree, or 'none'",
    ),
    ("DOOR", "reversibility and impact, from the task or issue"),
    (
        "PLAN_PATH",
        "absolute path to the plan, or 'none: the spec below is the plan'",
    ),
    (
        "SPEC",
        "exact changes: paths, symbols, invariants, target behaviour, from scout or reviewer evidence",
    ),
    (
        "OWNED_FILES",
        "files or one narrow folder the implementor may change",
    ),
    ("PLAYBOOK", "feature.md, bug-fix.md or refactoring.md"),
    (
        "EXTRA_CONSTRAINTS",
        "task-specific limits, or 'none'. For a reviewer brief, omit implementor persuasion and self-assessment.",
    ),
    (
        "BUNDLE",
        "absolute path of the documentation and source bundle",
    ),
    (
        "DOC_SCOPE",
        "'every doc in the bundle', or the doc paths this finder alone reviews when the bundle is split",
    ),
    (
        "FINDER_N",
        "this finder's number, 1 to 3; it writes RUN_DIR/findings-<n>.json",
    ),
    (
        "FINDINGS",
        "absolute path of quote-checked findings (or its JSON); only each finding's doc and code reach the brief",
    ),
    ("REQUEST", "the user's request, word for word"),
    ("QUESTION", "the one question to settle, a single decision"),
    (
        "CONTEXT",
        "what was gathered for the question: paths and line ranges, doc and ADR names (JSON list = one per line)",
    ),
    (
        "EARLIER",
        "earlier questions with the user's answers, or 'none'",
    ),
];

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let args = match SPEC.parse(args, false) {
        Ok(args) => args,
        Err(stop) => return stop.outcome(TOOL, HELP),
    };
    let names = match templates::names(context) {
        Ok(names) => names,
        Err(error) => return Outcome::failed(TOOL, &error),
    };
    if let Some(name) = args.value("--keys") {
        if !names.iter().any(|known| known == name) {
            let text = format!("--keys takes one of: {}\n", names.join(", "));
            return Outcome::default().with_code(1).with_err(text);
        }
        return keys(context, name).unwrap_or_else(|error| Outcome::failed(TOOL, &error));
    }
    let Some(name) = args
        .exactly::<1>()
        .ok()
        .and_then(|[name]| names.iter().find(|known| *known == name))
    else {
        return Stop::Usage.outcome(TOOL, HELP);
    };
    fill(context, name, &args).unwrap_or_else(|error| Outcome::failed(TOOL, &error))
}

/// A piece of a template: plain text, or the name of a `{{PLACEHOLDER}}`.
enum Piece<'t> {
    Text(&'t str),
    Key(&'t str),
}

fn is_key(name: &str) -> bool {
    !name.is_empty()
        && name
            .bytes()
            .all(|byte| byte.is_ascii_uppercase() || byte == b'_')
}

fn pieces(template: &str) -> Vec<Piece<'_>> {
    let mut found = Vec::new();
    let (mut start, mut from) = (0, 0);
    while let Some(open) = template[from..].find("{{").map(|at| from + at) {
        let after = &template[open + 2..];
        match after.find("}}").map(|len| &after[..len]) {
            Some(name) if is_key(name) => {
                found.push(Piece::Text(&template[start..open]));
                found.push(Piece::Key(name));
                start = open + name.len() + 4;
                from = start;
            }
            _ => from = open + 1,
        }
    }
    found.push(Piece::Text(&template[start..]));
    found
}

fn template(context: &Context, name: &str) -> Result<String, FixedError> {
    let shared = templates::text(context, templates::SHARED_RULES)?;
    Ok(templates::text(context, name)?.replace("{{SHARED_RULES}}", strip(&shared)))
}

fn used_keys(pieces: &[Piece<'_>]) -> BTreeSet<String> {
    pieces
        .iter()
        .filter_map(|piece| match piece {
            Piece::Key(name) => Some((*name).to_owned()),
            Piece::Text(_) => None,
        })
        .collect()
}

fn keys(context: &Context, name: &str) -> Result<Outcome, FixedError> {
    let template = template(context, name)?;
    let mut text = String::new();
    for key in used_keys(&pieces(&template)) {
        if OWN_KEYS.contains(&key.as_str()) {
            continue;
        }
        let what = KEYS
            .iter()
            .find(|(known, _)| *known == key)
            .map_or("(no description)", |(_, what)| what);
        let _ = writeln!(text, "{key}: {what}");
    }
    Ok(Outcome::printed(text))
}

fn values(context: &Context, args: &Args) -> Result<Map<String, Value>, FixedError> {
    let mut values = match args.value("--values") {
        None => Map::new(),
        Some(path) => match serde_json::from_str(&read_text(&context.path(path))?) {
            Ok(Value::Object(values)) => values,
            Ok(_) => return Err(FixedError::new("the --values file must hold a JSON object")),
            Err(_) => return Err(FixedError::new("the --values file is not valid JSON")),
        },
    };
    for pair in args.all("--set") {
        let (key, value) = pair.split_once('=').unwrap_or((pair, ""));
        values.insert(key.to_owned(), value.into());
    }
    if let Some(findings) = values.get_mut("FINDINGS") {
        *findings = barrier(context, findings)?.into();
    }
    Ok(values)
}

/// Keeps only the document and code quote of each finding. The refuter must not see the finder's reasons.
fn barrier(context: &Context, given: &Value) -> Result<String, FixedError> {
    let malformed = FixedError::new("FINDINGS has no list of findings with doc and code quotes");
    let read;
    let data = match given {
        Value::String(text) => {
            let is_json = text.trim_start().starts_with(['[', '{']);
            let text = if is_json {
                text.clone()
            } else {
                read_text(&context.path(text))?
            };
            read = serde_json::from_str(&text)
                .map_err(|_error| FixedError::new("FINDINGS is not valid JSON"))?;
            &read
        }
        other => other,
    };
    let findings = data
        .get("findings")
        .unwrap_or(data)
        .as_array()
        .ok_or_else(|| malformed.clone())?;
    let quote = |finding: &Value, side: &str| -> Option<Value> {
        let place = finding.get(side)?;
        Some(json!({
            "file": place.get("file")?, "line": place.get("line")?, "quote": place.get("quote")?,
        }))
    };
    let kept: Option<Vec<Value>> = findings
        .iter()
        .enumerate()
        .map(|(index, finding)| {
            Some(json!({
                "index": index, "doc": quote(finding, "doc")?, "code": quote(finding, "code")?,
            }))
        })
        .collect();
    Ok(plain_json(&Value::Array(kept.ok_or(malformed)?)))
}

/// Writes a value the way a template takes it: a list of texts is one item on each line.
fn as_text(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Array(items) => items
            .iter()
            .map(Value::as_str)
            .collect::<Option<Vec<_>>>()
            .map_or_else(|| plain_json(value), |lines| lines.join("\n")),
        other => plain_json(other),
    }
}

fn fill(context: &Context, name: &str, args: &Args) -> Result<Outcome, FixedError> {
    let mut values: BTreeMap<String, String> = values(context, args)?
        .iter()
        .map(|(key, value)| (key.clone(), as_text(value)))
        .collect();
    let template = template(context, name)?;
    let pieces = pieces(&template);
    let mut used = used_keys(&pieces);
    let wants_playbook = used.remove("PLAYBOOK_TEXT");
    if wants_playbook {
        // The text comes from the playbook that this value names, also when the template doesn't print the name.
        used.insert("PLAYBOOK".to_owned());
    }
    for (key, value) in DEFAULTS {
        if used.contains(key) {
            values
                .entry(key.to_owned())
                .or_insert_with(|| value.to_owned());
        }
    }
    let no_git =
        |_error| FixedError::new("the working folder is not in a Git checkout with a commit");
    if used.contains("REPO_ROOT") && !values.contains_key("REPO_ROOT") && name != "reviewer" {
        let root = context.git().worktree_root(&context.cwd).map_err(no_git)?;
        values.insert("REPO_ROOT".to_owned(), root.to_string_lossy().into_owned());
    }
    if used.contains("BASE_SHA") && !values.contains_key("BASE_SHA") {
        let head = context.git().head_sha(&context.cwd).map_err(no_git)?;
        values.insert("BASE_SHA".to_owned(), head);
    }
    if used.contains("EXPECTED_HEAD")
        && let Some(base) = values.get("BASE_SHA").cloned()
    {
        values.entry("EXPECTED_HEAD".to_owned()).or_insert(base);
    }
    if let Some(problem) = mismatch(name, &used, &values) {
        return Ok(Outcome::default().with_code(1).with_err(problem));
    }
    if wants_playbook {
        let key = values.get("PLAYBOOK").map_or("", String::as_str);
        match playbook(context, key)? {
            Some(text) => values.insert("PLAYBOOK_TEXT".to_owned(), text),
            None => {
                return Ok(Outcome::default()
                    .with_code(1)
                    .with_err("fill-brief: unknown playbook in PLAYBOOK\n"));
            }
        };
    }
    let text: String = pieces
        .iter()
        .map(|piece| match piece {
            Piece::Text(text) => text,
            Piece::Key(key) => values.get(*key).map_or("", String::as_str),
        })
        .collect();
    let out = match (args.value("--out"), values.get("RUN_DIR")) {
        (Some(out), _) => context.path(out),
        (None, Some(folder)) => context.path(folder).join("brief.md"),
        (None, None) => {
            return Err(FixedError::new("use --out for a template without RUN_DIR"));
        }
    };
    write(&out, &text)?;
    Ok(Outcome::printed(text + "\n"))
}

fn write(out: &PathBuf, text: &str) -> Result<(), FixedError> {
    out.parent()
        .map_or(Ok(()), fs::create_dir_all)
        .and_then(|()| fs::write(out, text))
        .map_err(|error| FixedError::from_io(&error))
}

/// Names the placeholders without a value and the values without a placeholder.
fn mismatch(
    name: &str,
    used: &BTreeSet<String>,
    values: &BTreeMap<String, String>,
) -> Option<String> {
    let missing: Vec<&str> = used
        .iter()
        .filter(|key| !values.contains_key(*key))
        .map(String::as_str)
        .collect();
    let unknown: Vec<&String> = values
        .keys()
        .filter(|key| !used.contains(*key) && *key != "SHARED_RULES")
        .collect();
    let mut text = String::new();
    if !missing.is_empty() {
        let _ = writeln!(text, "unfilled: {}", missing.join(", "));
    }
    if !unknown.is_empty() {
        // A name comes from the caller, so one that does not look like a placeholder is counted and not shown.
        let shown: Vec<&str> = unknown
            .iter()
            .map(|key| key.as_str())
            .filter(|key| is_key(key) && !has_secret(key))
            .collect();
        let hidden = unknown.len() - shown.len();
        let _ = write!(text, "not in the {name} template: {}", shown.join(", "));
        let _ = match (shown.is_empty(), hidden) {
            (_, 0) => writeln!(text),
            (true, _) => writeln!(text, "{hidden} value(s) without a placeholder name"),
            (false, _) => writeln!(text, " and {hidden} value(s) without a placeholder name"),
        };
    }
    (!text.is_empty()).then_some(text)
}

/// Returns a playbook's text with the skills and principles that it names, or `None` for an unknown playbook.
fn playbook(context: &Context, key: &str) -> Result<Option<String>, FixedError> {
    let owner = templates::owner(context)?;
    let hosts = Hosts::new(&context.runner, &context.env, Some(&context.cwd));
    let Some(found) = expand_playbook(&hosts, &context.cwd, key, &owner, &context.cwd)
        .map_err(|error| reason(&error))?
    else {
        return Ok(None);
    };
    let mut text = strip(&parse_frontmatter(&found.content)?.body).to_owned();
    for (section, label) in [("skills", "Skills"), ("principles", "Principles")] {
        let names: Vec<String> = found
            .skills
            .iter()
            .filter(|skill| skill.section == section)
            .map(|skill| format!("`{}`", skill.skill))
            .collect();
        if !names.is_empty() {
            let _ = write!(text, "\n\n{label}: {}", names.join(", "));
        }
    }
    Ok(Some(text))
}
