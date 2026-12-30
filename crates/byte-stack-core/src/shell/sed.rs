//! Reads what a `sed` call writes.

use std::slice::Iter;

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
/// The same goes for a script file, an unknown or shortened option, and a word that only the shell knows and that can
/// be an option.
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
        if may_be_option(arg) || is_short_form(text) {
            return None;
        }
        if !text.starts_with('-') || text == "-" {
            plain = plain.or(Some(arg));
        } else {
            match read_option(text)? {
                SedOption::Switches | SedOption::InPlace => {}
                SedOption::Expression(at) => expressions.push(option_value(arg, at, &mut rest)?),
                SedOption::Length(at) => {
                    // The shell can split a computed length into more options.
                    option_value(arg, at, &mut rest)?.known()?;
                }
                SedOption::File(_) => return None,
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

/// One word of `sed` options. A number is where the value starts, and `None` means that the next word is the value.
enum SedOption {
    /// Options without a value.
    Switches,
    /// `-i` or `--in-place`, which can follow switches, as in `-ni`. The rest of the word is the backup suffix.
    InPlace,
    /// `-e` or `--expression`.
    Expression(Option<usize>),
    /// `-f` or `--file`.
    File(Option<usize>),
    /// `-l` or `--line-length`.
    Length(Option<usize>),
}

/// Reads an option word. Returns `None` for an unknown option.
fn read_option(text: &str) -> Option<SedOption> {
    if text.starts_with("--") {
        // An empty value after `=` is still a value.
        let (name, value) = match text.split_once('=') {
            Some((name, value)) => (name, Some(text.len() - value.len())),
            None => (text, None),
        };
        // GNU `sed` takes the start of a long name when it fits one option.
        let mut names = LONG_OPTIONS.iter().filter(|full| full.starts_with(name));
        let full = names.next().filter(|_| names.next().is_none())?;
        return match *full {
            "--expression" => Some(SedOption::Expression(value)),
            "--file" => Some(SedOption::File(value)),
            "--line-length" => Some(SedOption::Length(value)),
            "--in-place" => Some(SedOption::InPlace),
            _ => Some(SedOption::Switches),
        };
    }
    for (at, letter) in text.char_indices().skip(1) {
        let value = (at + 1 < text.len()).then_some(at + 1);
        match letter {
            'e' => return Some(SedOption::Expression(value)),
            'f' => return Some(SedOption::File(value)),
            'l' => return Some(SedOption::Length(value)),
            'i' => return Some(SedOption::InPlace),
            'n' | 'E' | 'r' | 's' | 'u' | 'z' | 'b' => {}
            _ => return None,
        }
    }
    Some(SedOption::Switches)
}

/// Returns an option's value: the rest of its word, or the next word.
fn option_value(arg: &Arg, at: Option<usize>, rest: &mut Iter<'_, Arg>) -> Option<Arg> {
    match at {
        Some(at) => Some(arg.after(at)),
        None => rest.next().cloned(),
    }
}

/// The long GNU options that this reader knows.
const LONG_OPTIONS: [&str; 16] = [
    "--binary",
    "--debug",
    "--expression",
    "--file",
    "--follow-symlinks",
    "--in-place",
    "--line-length",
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

/// Reports a long option whose name is not written in full.
fn is_short_form(text: &str) -> bool {
    let name = text.split_once('=').map_or(text, |(name, _)| name);
    name.starts_with("--") && !LONG_OPTIONS.contains(&name)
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
    // The `e` flag is not here: it runs the result as a command, so the replacement is not the text that is written.
    flags
        .chars()
        .all(|c| c.is_ascii_digit() || "gpiIw".contains(c))
        .then_some(replacement)
}

/// Reports a `sed` call that changes its files, with `-i` or any form of `--in-place` that GNU `sed` takes.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::{Arg, sed_in_place};
///
/// assert!(sed_in_place(&["--in", "s/a/b/", "x"].map(Arg::literal)));
/// assert!(!sed_in_place(&["-e", "-i", "x"].map(Arg::literal)));
/// ```
#[must_use]
pub fn sed_in_place(args: &[Arg]) -> bool {
    in_place_files(args).is_some()
}

/// Returns the files that `sed -i` changes, or `None` without `-i`.
///
/// An unknown option can hold the script or take the next word. Then every plain word counts as a file.
pub(super) fn in_place_files(args: &[Arg]) -> Option<Vec<Arg>> {
    let mut files = Vec::new();
    let mut in_place = false;
    let mut has_script = false;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let text = arg.text.as_str();
        if text == "--" {
            files.extend(rest.by_ref().cloned());
        } else if !text.starts_with('-') || text == "-" {
            files.push(arg.clone());
        } else {
            match read_option(text) {
                Some(SedOption::Switches) => {}
                Some(SedOption::InPlace) => {
                    in_place = true;
                    has_script |= arg.known().is_none();
                }
                Some(SedOption::Expression(at) | SedOption::File(at)) => {
                    has_script = true;
                    option_value(arg, at, &mut rest);
                }
                Some(SedOption::Length(at)) => {
                    if option_value(arg, at, &mut rest).is_some_and(|value| value.known().is_none())
                    {
                        has_script = true;
                    }
                }
                None => {
                    has_script = true;
                    in_place |= !text.starts_with("--") && text.contains('i');
                }
            }
        }
    }
    if !in_place {
        return None;
    }
    if !has_script && !files.is_empty() {
        files.remove(0);
    }
    Some(files)
}
