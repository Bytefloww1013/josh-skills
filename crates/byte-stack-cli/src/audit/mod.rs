//! Plans, reports, applies and settles an audit of the byte-stack skills.

mod apply;
mod checks;
mod judgment;
mod markdown;
mod plan;
mod report;
mod state;

use std::collections::BTreeSet;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use byte_stack_core::fs_safe::AssetError;
use byte_stack_core::git::GitError;
use byte_stack_core::safety::FixedError;
use serde_json::Value;

use crate::context::Context;
use crate::outcome::Outcome;

const HELP: &str = include_str!("../help/audit.txt");

/// The name of the plugin that an audit reads.
const PLUGIN: &str = "byte-stack";

/// The plugin in its source checkout, relative to the top.
const PLUGIN_DIR: &str = "plugins/byte-stack";

/// Folders that are never a part of the plugin.
const SKIP_DIRS: [&str; 2] = ["__pycache__", ".git"];

const MANIFESTS: [&str; 3] = [
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".antigravity-plugin/plugin.json",
];

/// The message of a run that stopped. It holds fixed text, and names that the plugin itself ships.
#[derive(Debug)]
struct Refusal(String);

type Done<T = ()> = Result<T, Refusal>;

impl From<&str> for Refusal {
    fn from(text: &str) -> Self {
        Self(text.to_owned())
    }
}

impl From<String> for Refusal {
    fn from(text: String) -> Self {
        Self(text)
    }
}

impl From<FixedError> for Refusal {
    fn from(error: FixedError) -> Self {
        Self(error.to_string())
    }
}

impl From<io::Error> for Refusal {
    fn from(error: io::Error) -> Self {
        FixedError::from_io(&error).into()
    }
}

impl From<AssetError> for Refusal {
    fn from(error: AssetError) -> Self {
        error.reason().clone().into()
    }
}

impl From<GitError> for Refusal {
    fn from(error: GitError) -> Self {
        error.fixed().into()
    }
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    if args.iter().any(|arg| arg == "--help" || arg == "-h") {
        return Outcome::printed(HELP);
    }
    match dispatch(context, args) {
        Ok(()) => Outcome::default(),
        Err(Refusal(text)) => Outcome::usage(&(text + "\n")),
    }
}

fn dispatch(context: &Context, args: &[String]) -> Done {
    let plugin = Plugin::locate(context)?;
    match args.split_first() {
        None => Err(format!(
            "usage error: pass plan, tests, report, apply, or settle\nValid skills: {}",
            shown(&list_skills(&plugin.root))
        )
        .into()),
        Some((command, rest)) => match command.as_str() {
            "plan" => plan::run(context, &plugin, rest),
            "tests" => apply::tests(context, &plugin, rest),
            "report" => report::run(context, &plugin, rest),
            "apply" => apply::apply(context, &plugin, rest),
            "settle" => apply::settle(context, &plugin, rest),
            _ => Err("unknown subcommand; expected plan, tests, report, apply, or settle".into()),
        },
    }
}

/// The installed plugin that this program belongs to.
#[derive(Debug)]
struct Plugin {
    root: PathBuf,
    version: String,
}

impl Plugin {
    fn locate(context: &Context) -> Done<Self> {
        const ALONE: &str = "audit needs the byte-stack plugin around it";
        let bmode = context.bmode_dir.as_deref().ok_or(ALONE)?;
        let bmode = fs::canonicalize(bmode)?;
        let root = bmode.ancestors().nth(2).ok_or(ALONE)?.to_path_buf();
        let manifest = read_manifest(&root).ok_or(ALONE)?;
        if manifest["name"] != PLUGIN || !root.join("skills").is_dir() {
            return Err(ALONE.into());
        }
        let version = match &manifest["version"] {
            Value::Null => "unknown".to_owned(),
            Value::String(text) => text.clone(),
            other => other.to_string(),
        };
        Ok(Self { root, version })
    }

    /// Finds the checkout that holds the plugin's source, or `None` for an installed copy.
    fn checkout(&self, context: &Context) -> Option<PathBuf> {
        let repo = self.root.ancestors().nth(2)?;
        let is_source = self.root == repo.join(PLUGIN_DIR)
            && repo.join("tests/test_byte_stack_routing.py").is_file()
            && repo.join("scripts/verify.sh").is_file();
        let top = is_source.then(|| context.git().worktree_root(repo).ok())??;
        (fs::canonicalize(top).ok()? == repo).then(|| repo.to_path_buf())
    }
}

/// Reads the first manifest that is there.
fn read_manifest(root: &Path) -> Option<Value> {
    let path = MANIFESTS
        .iter()
        .map(|name| root.join(name))
        .find(|path| is_plain_file(path))?;
    serde_json::from_slice(&fs::read(path).ok()?).ok()
}

/// Reports a regular file that is no symlink.
fn is_plain_file(path: &Path) -> bool {
    path.symlink_metadata().is_ok_and(|meta| meta.is_file())
}

fn names_in(folder: &Path) -> Vec<String> {
    fs::read_dir(folder)
        .into_iter()
        .flatten()
        .filter_map(|entry| entry.ok()?.file_name().into_string().ok())
        .collect()
}

fn list_skills(root: &Path) -> BTreeSet<String> {
    let skills = root.join("skills");
    names_in(&skills)
        .into_iter()
        .filter(|name| is_plain_file(&skills.join(name).join("SKILL.md")))
        .collect()
}

fn list_playbooks(root: &Path) -> BTreeSet<String> {
    let playbooks = root.join("skills/bmode/playbooks");
    names_in(&playbooks)
        .into_iter()
        .filter(|name| is_plain_file(&playbooks.join(name)))
        .filter_map(|name| name.strip_suffix(".md").map(str::to_owned))
        .collect()
}

/// Reports a bare lowercase kebab-case name.
fn is_name(text: &str) -> bool {
    text.split('-').all(|part| {
        !part.is_empty()
            && part
                .bytes()
                .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit())
    })
}

/// Joins names for a message. A name of another form is left out, because a message never holds untrusted text.
fn shown<'n>(names: impl IntoIterator<Item = &'n String>) -> String {
    let safe: Vec<&str> = names
        .into_iter()
        .map(String::as_str)
        .filter(|name| is_name(name))
        .collect();
    safe.join(", ")
}

/// Refuses a folder name that is empty or can't be shown on one line.
fn check_folder_text(raw: &str, refusal: &str) -> Done {
    if raw.is_empty() || raw.contains(['\0', '\n', '\r']) {
        return Err(refusal.into());
    }
    Ok(())
}

/// Reads the only argument of `tests`, `report`, `apply` and `settle`: the folder of an audit.
fn run_dir(context: &Context, raw: &str) -> Done<PathBuf> {
    check_folder_text(raw, "invalid RUN_DIR argument")?;
    let path = context.path(raw);
    if !path.symlink_metadata().is_ok_and(|meta| meta.is_dir()) {
        return Err("RUN_DIR must be an existing directory".into());
    }
    Ok(fs::canonicalize(path)?)
}

/// Writes a text file of an audit. It does not follow a symlink that someone put there.
fn write_text(path: &Path, text: &str) -> Done {
    if path.is_symlink() {
        return Err("a file in RUN_DIR must not be a symlink".into());
    }
    Ok(fs::write(path, text)?)
}

/// Splits a plugin-relative path, or returns `None` for one that is absolute, not plain, or leaves the plugin.
fn plain_parts(path: &str) -> Option<Vec<&str>> {
    let parts: Vec<&str> = path.split('/').collect();
    let plain = !path.contains(['\0', '\n', '\r', '\\'])
        && parts.iter().all(|part| !matches!(*part, "" | "." | ".."));
    plain.then_some(parts)
}
