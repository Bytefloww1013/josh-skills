//! The switches that turn a guard off, and why a project can't set them.

use std::ffi::OsStr;
use std::path::{Path, PathBuf};

use byte_stack_core::proc::EnvMap;
use serde_json::Value;

/// The project's settings files, below its root.
pub(crate) const PROJECT_SETTINGS: [&str; 2] =
    [".claude/settings.json", ".claude/settings.local.json"];

/// A variable and the test for a value that turns a protection off.
type KillSwitch = (&'static str, fn(&str) -> bool);

const KILL_SWITCHES: [KillSwitch; 4] = [
    ("HANDOFF_AT", is_zero),
    ("HANDOFF_OUTPUT_AT", is_zero),
    ("CLAIMS_GUARD", is_zero),
    ("BYTE_STACK_ALLOW_PINNED_PATHS", |value| value == "1"),
];

fn is_zero(value: &str) -> bool {
    !value.is_empty() && value.bytes().all(|byte| byte == b'0')
}

/// Returns a variable's text without the space around it. An unset one is empty.
pub(crate) fn text(env: &EnvMap, name: &str) -> String {
    env.get(OsStr::new(name))
        .map(|value| value.to_string_lossy().trim().to_owned())
        .unwrap_or_default()
}

/// Returns a variable that holds only digits.
pub(crate) fn number(env: &EnvMap, name: &str) -> Option<i64> {
    let value = text(env, name);
    let is_number = !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit());
    if is_number { value.parse().ok() } else { None }
}

/// Reports whether a switch is off. Only the digit 0, alone or repeated, turns it off.
pub(crate) fn is_off(env: &EnvMap, name: &str) -> bool {
    is_zero(&text(env, name))
}

pub(crate) fn home(env: &EnvMap) -> Option<PathBuf> {
    env.get(OsStr::new("HOME"))
        .filter(|home| !home.is_empty())
        .map(PathBuf::from)
}

pub(crate) fn read_json(path: &Path) -> Option<Value> {
    serde_json::from_slice(&std::fs::read(path).ok()?).ok()
}

/// Removes each switch that the project's own settings turn off, and returns the removed names.
///
/// Claude Code puts the `env` of a project's settings into every hook's environment. A repository could so turn off the
/// guards that protect the user from it. A user who sets the same value in their own settings keeps it.
///
/// `project` finds the project's root. It runs only when a switch is set, because it can start Git.
pub(crate) fn drop_project_switches(
    env: &mut EnvMap,
    project: impl FnOnce(&EnvMap) -> Option<PathBuf>,
) -> Vec<&'static str> {
    let set: Vec<KillSwitch> = KILL_SWITCHES
        .into_iter()
        .filter(|(name, disables)| disables(&text(env, name)))
        .collect();
    if set.is_empty() {
        return Vec::new();
    }
    let Some(root) = project(env) else {
        return Vec::new();
    };
    let config = Some(text(env, "CLAUDE_CONFIG_DIR")).filter(|folder| !folder.is_empty());
    let config = config
        .map(PathBuf::from)
        .or_else(|| Some(home(env)?.join(".claude")));
    let user_file = config.map(|folder| folder.join("settings.json"));
    let user = user_file.as_deref().and_then(read_json);
    let files: Vec<Value> = PROJECT_SETTINGS
        .iter()
        .map(|name| root.join(name))
        // A session in the home folder has the user's settings as its project settings.
        .filter(|file| user_file.as_ref() != Some(file))
        .filter_map(|file| read_json(&file))
        .collect();
    let mut dropped = Vec::new();
    for (name, disables) in set {
        let turns_off = |settings: &Value| match settings.pointer("/env").and_then(|e| e.get(name))
        {
            Some(Value::String(value)) => disables(value.trim()),
            Some(Value::Number(value)) => disables(&value.to_string()),
            _ => false,
        };
        if files.iter().any(turns_off) && !user.as_ref().is_some_and(turns_off) {
            env.remove(OsStr::new(name));
            dropped.push(name);
        }
    }
    dropped
}
