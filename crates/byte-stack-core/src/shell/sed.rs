//! Reads what a `sed` call writes.

use super::analyze::Arg;
use crate::rx::rx;

rx! {
    /// One `a`, `i` or `c` command with an address. Group 1 is its text.
    TEXT_COMMAND = r"(?s)\A\s*(?:\d+|\$|/(?:\\.|[^/\\\n])*/)(?:\s*,\s*(?:\d+|\$|/(?:\\.|[^/\\\n])*/))?\s*[aic]\\?\n?(.*)\z"
}

/// Returns the text that `sed` puts into the file: each `s` replacement, and the text of each `a`, `i` or `c` command
/// with an address.
///
/// Returns `None` when an expression is something else or is not known, so that the caller warns instead of guessing.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::{Arg, sed_written_text};
///
/// let args = ["-i", "s/old/new/", "notes.md"].map(Arg::literal);
/// assert_eq!(sed_written_text(&args), Some(vec!["new".to_owned()]));
/// ```
#[must_use]
pub fn sed_written_text(args: &[Arg]) -> Option<Vec<String>> {
    let mut expressions: Vec<Arg> = Vec::new();
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        if arg.text == "-e" || arg.text == "--expression" {
            expressions.extend(rest.next().cloned());
        } else if let Some(at) = expression_start(&arg.text) {
            expressions.push(arg.after(at));
        } else if is_script_file(&arg.text) {
            return None;
        }
    }
    if expressions.is_empty() {
        expressions.extend(args.iter().find(|arg| !arg.text.starts_with('-')).cloned());
    }
    expressions
        .iter()
        .map(|arg| written_text(arg.known()?))
        .collect()
}

/// Returns where the expression starts in `--expression=...` or `-e...`.
fn expression_start(text: &str) -> Option<usize> {
    ["--expression=", "-e"]
        .into_iter()
        .find(|option| text.len() > option.len() && text.starts_with(option))
        .map(str::len)
}

fn is_script_file(text: &str) -> bool {
    text.starts_with("--file") || (text.starts_with("-f") && !text.starts_with("--"))
}

fn written_text(expression: &str) -> Option<String> {
    if let Some(groups) = TEXT_COMMAND.groups(expression) {
        return groups.get(1).copied().flatten().map(str::to_owned);
    }
    let mut chars = expression.strip_prefix('s')?.chars();
    let delimiter = chars
        .next()
        .filter(|c| !c.is_alphanumeric() && !matches!(c, '\\' | '\n'))?;
    let mut parts = vec![String::new()];
    while let Some(ch) = chars.next() {
        if ch == delimiter {
            parts.push(String::new());
            continue;
        }
        let part = parts.last_mut()?;
        part.push(ch);
        if ch == '\\' {
            part.extend(chars.next());
        }
    }
    let [_, replacement, flags] = <[String; 3]>::try_from(parts).ok()?;
    flags
        .chars()
        .all(|c| c.is_ascii_digit() || "gpiIwe".contains(c))
        .then_some(replacement)
}

/// Returns the files that `sed -i` changes, or nothing without `-i`.
pub(super) fn in_place_files(args: &[Arg]) -> Vec<Arg> {
    let is_in_place = |arg: &Arg| {
        let text = &arg.text;
        text.starts_with("--in-place")
            || text.strip_prefix('-').is_some_and(|flags| {
                !flags.starts_with('-')
                    && flags.find('i').is_some_and(|at| {
                        // `-e` and `-f` take the rest of the word, so an `i` after one is no flag.
                        !flags[..at].contains(['e', 'f', 'l'])
                    })
            })
    };
    if !args.iter().any(is_in_place) {
        return Vec::new();
    }
    let mut files = Vec::new();
    let mut has_script = false;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let text = arg.text.as_str();
        if matches!(text, "-e" | "--expression" | "-f" | "--file") {
            has_script = true;
            rest.next();
        } else if expression_start(text).is_some() || is_script_file(text) {
            has_script = true;
        } else if text == "--" {
            files.extend(rest.by_ref().cloned());
        } else if !text.starts_with('-') || text.len() == 1 {
            files.push(arg.clone());
        }
    }
    if !has_script && !files.is_empty() {
        files.remove(0);
    }
    files
}
