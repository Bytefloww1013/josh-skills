//! Reads what a `sed` call writes.

use super::analyze::{Arg, ArgKind};
use crate::rx::rx;

rx! {
    /// One `a`, `i` or `c` command with an address. Group 1 is its text.
    TEXT_COMMAND = r"(?s)\A\s*(?:\d+|\$|/(?:\\.|[^/\\\n])*/)(?:\s*,\s*(?:\d+|\$|/(?:\\.|[^/\\\n])*/))?\s*[aic]\\?\n?(.*)\z"
}

/// Returns the text that `sed` puts into the file: each `s` replacement, and the text of each `a`, `i` or `c` command
/// with an address.
///
/// Returns `None` when an expression is something else or is not known, so that the caller warns instead of guessing.
/// The same goes for a script file, an unknown option, and a word that only the shell knows and that can be an option.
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
    let mut plain: Option<&Arg> = None;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let text = arg.text.as_str();
        if text == "--" {
            plain = plain.or_else(|| rest.next());
            break;
        }
        if may_be_option(arg) {
            return None;
        }
        if !text.starts_with('-') || text == "-" {
            plain = plain.or(Some(arg));
        } else {
            // A value that is not in the word is the next word.
            let mut value = |at: usize| {
                if at < text.len() {
                    Some(arg.after(at))
                } else {
                    rest.next().cloned()
                }
            };
            match read_option(text)? {
                SedOption::Switches => {}
                SedOption::Expression(at) => expressions.push(value(at)?),
                SedOption::Length(at) => {
                    value(at)?;
                }
            }
        }
    }
    if expressions.is_empty() {
        expressions.extend(plain.cloned());
    }
    expressions
        .iter()
        .map(|arg| written_text(arg.known()?))
        .collect()
}

/// Reports a word that only the shell knows and that can become an option.
fn may_be_option(arg: &Arg) -> bool {
    match arg.kind {
        ArgKind::Literal => false,
        ArgKind::File(_) => true,
        // A glob such as `docs/*.md` keeps its first letters, and its matches are not split.
        ArgKind::Computed => {
            arg.text.contains(['$', '`']) || arg.text.starts_with(['-', '*', '?', '[', '{'])
        }
    }
}

/// One word of `sed` options. A number is where the value starts, or the word's length when the next word holds it.
enum SedOption {
    /// Options without a value.
    Switches,
    /// `-e` or `--expression`, which can follow switches, as in `-ne`.
    Expression(usize),
    /// `-l` or `--line-length`.
    Length(usize),
}

/// Reads an option word. Returns `None` for a script file and for an unknown option.
fn read_option(text: &str) -> Option<SedOption> {
    if text.starts_with("--") {
        let (name, value) = match text.split_once('=') {
            Some((name, value)) => (name, text.len() - value.len()),
            None => (text, text.len()),
        };
        return match name {
            "--expression" => Some(SedOption::Expression(value)),
            "--line-length" => Some(SedOption::Length(value)),
            _ => LONG_SWITCHES.contains(&name).then_some(SedOption::Switches),
        };
    }
    for (at, letter) in text.char_indices().skip(1) {
        match letter {
            'e' => return Some(SedOption::Expression(at + 1)),
            'l' => return Some(SedOption::Length(at + 1)),
            // The rest of the word is the suffix of the backup file.
            'i' => return Some(SedOption::Switches),
            'n' | 'E' | 'r' | 's' | 'u' | 'z' | 'b' => {}
            _ => return None,
        }
    }
    Some(SedOption::Switches)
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

/// The long GNU options without a value in the next word.
const LONG_SWITCHES: [&str; 13] = [
    "--binary",
    "--debug",
    "--follow-symlinks",
    "--in-place",
    "--null-data",
    "--posix",
    "--quiet",
    "--regexp-extended",
    "--sandbox",
    "--separate",
    "--silent",
    "--unbuffered",
    "--zero-terminated",
];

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
    // The `e` flag is not here: it runs the result as a command, so the replacement is not the text that is written.
    flags
        .chars()
        .all(|c| c.is_ascii_digit() || "gpiIw".contains(c))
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
