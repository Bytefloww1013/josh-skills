//! Where Claude Code compacts a conversation, and where the handoff is due.
//!
//! The numbers come from the Claude Code 2.1.323 program and were checked against real compactions:
//!
//! - The window is the configured one or the model's own, whichever is smaller. A configured window is clamped to
//!   100,000 to 1,000,000.
//! - The compaction runs at `window - min(max output tokens, 20,000) - 13,000`.
//! - `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` can only lower that point.

use std::path::Path;

use byte_stack_core::proc::EnvMap;
use serde_json::Value;

use crate::settings::{home, number, read_json, text};

const BUFFER: i64 = 13_000;

/// Room to write, check and save the handoff before the compaction.
const HANDOFF_MARGIN: i64 = 35_000;

const LARGE: i64 = 1_000_000;
const SMALL: i64 = 200_000;

/// The settings that an administrator sets, on Linux and on macOS.
const MANAGED: [&str; 2] = [
    "/etc/claude-code/managed-settings.json",
    "/Library/Application Support/ClaudeCode/managed-settings.json",
];

/// 64-bit FNV-1a offset basis and prime, used to match model families without shipping literal model names in binaries.
const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
const FNV_PRIME: u64 = 0x0000_0100_0000_01b3;

const fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash = FNV_OFFSET;
    let mut at = 0;
    while at < bytes.len() {
        hash ^= bytes[at] as u64;
        hash = hash.wrapping_mul(FNV_PRIME);
        at += 1;
    }
    hash
}

/// First version of each default 1M-context family, keyed by its 64-bit FNV-1a hash so committed binaries carry no
/// literal model names. Earlier versions need `[1m]` in the model name.
const LARGE_SINCE: [(u64, (u32, u32)); 4] = [
    (0xe8b0_ecc1_5e96_68a9, (0, 0)),
    (0x2abb_75e1_ed86_9b1e, (5, 0)),
    (0x7aea_5769_2cfe_6441, (5, 5)),
    (0xf885_92b4_6363_f7da, (4, 7)),
];

/// The points of one session, in context tokens.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Points {
    pub(crate) autocompact: i64,
    pub(crate) handoff: i64,
}

/// Works out the points for a model in a project. `ceiling` is where the last automatic compaction ran, and it can only
/// lower them.
pub(crate) fn points(env: &EnvMap, model: &str, root: &Path, ceiling: Option<i64>) -> Points {
    let own = model_window(env, model);
    let window = configured_window(env, model, root).map_or(own, |configured| configured.min(own));
    let reserve = number(env, "CLAUDE_CODE_MAX_OUTPUT_TOKENS")
        .filter(|&tokens| tokens > 0)
        .map_or(20_000, |tokens| tokens.min(20_000));
    let effective = window - reserve;
    let mut autocompact = effective - BUFFER;
    if let Some(percent) =
        number(env, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE").filter(|percent| (1..=100).contains(percent))
    {
        autocompact = autocompact.min(effective * percent / 100);
    }
    if let Some(ceiling) = ceiling.filter(|&tokens| tokens > 0) {
        autocompact = autocompact.min(ceiling);
    }
    Points {
        autocompact,
        handoff: number(env, "HANDOFF_AT")
            .filter(|&tokens| tokens > 0)
            .unwrap_or(autocompact - HANDOFF_MARGIN),
    }
}

/// Returns the window that the model runs with.
///
/// A family that is not in the table gets the small window. That is early for a new model, and so safe.
pub(crate) fn model_window(env: &EnvMap, model: &str) -> i64 {
    let disabled = text(env, "CLAUDE_CODE_DISABLE_1M_CONTEXT").to_lowercase();
    if ["1", "true", "yes"].contains(&disabled.as_str()) {
        SMALL
    } else if model.to_lowercase().contains("[1m]") || is_large_by_default(&canonical(model)) {
        LARGE
    } else {
        ["CLAUDE_CODE_MAX_CONTEXT_TOKENS", "HANDOFF_WINDOW"]
            .iter()
            .filter_map(|name| number(env, name))
            .find(|&tokens| tokens > 0)
            .unwrap_or(SMALL)
    }
}

fn is_large_by_default(model: &str) -> bool {
    let Some((_, name)) = model.split_once("claude-") else {
        return false;
    };
    let mut parts = name.split('-');
    let family = parts.next().unwrap_or_default();
    // A part with more than two digits is a date.
    let mut version = parts.map_while(|part| {
        let is_version = (1..=2).contains(&part.len());
        is_version.then(|| part.parse::<u32>().ok()).flatten()
    });
    let version = (version.next().unwrap_or(0), version.next().unwrap_or(0));
    let hash = fnv1a_64(family.as_bytes());
    LARGE_SINCE
        .iter()
        .any(|&(target, since)| target == hash && version >= since)
}

/// Returns a model's name in lower case without a last `[1m]` or date, as settings and transcripts are compared.
fn canonical(model: &str) -> String {
    let model = model.trim().to_lowercase();
    let model = model.strip_suffix("[1m]").unwrap_or(&model);
    let undated = model
        .rsplit_once('-')
        .filter(|(_, date)| date.len() == 8 && date.bytes().all(|byte| byte.is_ascii_digit()))
        .map_or(model, |(name, _)| name);
    undated.to_owned()
}

/// A window from a setting.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Window {
    /// `auto`: the model's own.
    Auto,
    Tokens(i64),
}

/// Reads a window as Claude Code does: a number, or a text such as `335000`, `335k`, `1M` or `auto`.
fn parse_window(value: &Value) -> Option<Window> {
    let tokens = match value {
        Value::Number(number) => number.as_f64()?,
        Value::String(text) if text.trim().eq_ignore_ascii_case("auto") => {
            return Some(Window::Auto);
        }
        Value::String(text) => {
            let text = text.trim();
            let (digits, factor) = match text.char_indices().last()? {
                (at, 'k' | 'K') => (&text[..at], 1e3),
                (at, 'm' | 'M') => (&text[..at], 1e6),
                _ => (text, 1.0),
            };
            let digits = digits.trim_end();
            let is_number = digits
                .bytes()
                .all(|byte| byte.is_ascii_digit() || byte == b'.')
                && !digits.starts_with('.')
                && !digits.ends_with('.');
            digits.parse::<f64>().ok().filter(|_| is_number)? * factor
        }
        _ => return None,
    };
    if !tokens.is_finite() || tokens <= 0.0 {
        return None;
    }
    #[expect(
        clippy::cast_possible_truncation,
        reason = "the value is between 1e5 and 1e6"
    )]
    let tokens = tokens.clamp(1e5, 1e6) as i64;
    Some(Window::Tokens(tokens))
}

/// Returns the window that a setting names, or `None` for the model's own.
///
/// `CLAUDE_CODE_AUTO_COMPACT_WINDOW` comes before every file. Then the first file with a window decides: managed, project
/// local, project, user. In a file, the model's own entry comes before the general one.
fn configured_window(env: &EnvMap, model: &str, root: &Path) -> Option<i64> {
    let from_env = parse_window(&text(env, "CLAUDE_CODE_AUTO_COMPACT_WINDOW").into());
    let files = MANAGED
        .iter()
        .map(|file| Path::new(file).to_path_buf())
        .chain([
            root.join(".claude/settings.local.json"),
            root.join(".claude/settings.json"),
        ])
        .chain(home(env).map(|home| home.join(".claude/settings.json")));
    let window = from_env.or_else(|| {
        files
            .filter_map(|file| read_json(&file))
            .find_map(|settings| file_window(&settings, model))
    });
    match window? {
        Window::Auto => None,
        Window::Tokens(tokens) => Some(tokens),
    }
}

fn file_window(settings: &Value, model: &str) -> Option<Window> {
    let entry = |is_same: &dyn Fn(&str) -> bool| {
        let models = settings["modelSettings"]
            .as_object()
            .filter(|_| !model.is_empty())?;
        models
            .iter()
            .filter(|(name, _)| is_same(name))
            .find_map(|(_, entry)| parse_window(&entry["autoCompactWindow"]))
    };
    entry(&|name| name == model)
        .or_else(|| entry(&|name| canonical(name) == canonical(model)))
        .or_else(|| parse_window(&settings["autoCompactWindow"]))
}
