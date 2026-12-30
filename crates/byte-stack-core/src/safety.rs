//! Fixed-text errors, and the rules that keep secrets and home paths out of files and output.

use std::borrow::Cow;
use std::fmt;
use std::io::{self, Write};
use std::path::Path;

use serde_json::Value;

use crate::fs_safe::resolve_lenient;
use crate::json::{Layout, Style, dumps};
use crate::rx::{Rx, lines_keep_ends, rx};

/// A short name that is safe to print: ASCII letters, digits, `.`, `_`, `-` and `/`, with no home path in it.
///
/// Use it for a role, a field or an asset key that a message has to name.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct SafeLabel(String);

impl SafeLabel {
    /// The longest label, in bytes.
    pub const MAX_LEN: usize = 120;

    /// Returns `None` when the text holds anything but label characters, or looks like a path from a root.
    #[must_use]
    pub fn new(text: &str) -> Option<Self> {
        let plain = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'/');
        let safe = !text.is_empty()
            && text.len() <= Self::MAX_LEN
            && !text.starts_with('/')
            && text.bytes().all(plain)
            && !has_local_path(text, false)
            && !has_secret(text);
        safe.then(|| Self(text.to_owned()))
    }

    /// Returns the label's text.
    #[must_use]
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for SafeLabel {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// An error whose message is safe to print, because no constructor takes free text from the outside.
///
/// The message is a literal from the source code. It can end in a [`SafeLabel`] or a number.
///
/// ```
/// use byte_stack_core::safety::{FixedError, SafeLabel};
///
/// const NO_FILE: FixedError = FixedError::new("expected regular file");
/// assert_eq!(NO_FILE.to_string(), "expected regular file");
/// assert!(SafeLabel::new("$(cat secret)").is_none());
/// ```
///
/// A string that exists only at run time does not compile:
///
/// ```compile_fail
/// let argument = std::env::args().next().unwrap();
/// byte_stack_core::safety::FixedError::new(&argument);
/// ```
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FixedError(Cow<'static, str>);

impl FixedError {
    /// Makes an error from a literal.
    #[must_use]
    pub const fn new(message: &'static str) -> Self {
        Self(Cow::Borrowed(message))
    }

    /// Makes an error that names one checked label: `before`, the label, then `after`.
    #[must_use]
    pub fn labelled(before: &'static str, label: &SafeLabel, after: &'static str) -> Self {
        Self(Cow::Owned(format!("{before}{label}{after}")))
    }

    /// Makes an error that holds one number: `before`, the number, then `after`.
    #[must_use]
    pub fn counted(before: &'static str, count: i64, after: &'static str) -> Self {
        Self(Cow::Owned(format!("{before}{count}{after}")))
    }

    /// Puts two fixed messages together.
    #[must_use]
    pub fn joined(self, after: &Self) -> Self {
        Self(Cow::Owned(format!("{self}{after}")))
    }

    /// Names the operating system's reason for a failed call, without the path that the call used.
    #[must_use]
    pub fn from_io(error: &io::Error) -> Self {
        let Some(code) = error.raw_os_error() else {
            return Self::new("os error");
        };
        let text = io::Error::from_raw_os_error(code).to_string();
        let reason = text.split(" (os error ").next().unwrap_or("os error");
        Self(Cow::Owned(reason.to_owned()))
    }

    /// Returns the message.
    #[must_use]
    pub fn message(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for FixedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for FixedError {}

/// A host's plugin registry could not be read or parsed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RegistryError(FixedError);

impl RegistryError {
    /// Wraps the fixed text that says what is wrong with the registry.
    #[must_use]
    pub const fn new(reason: FixedError) -> Self {
        Self(reason)
    }
}

impl fmt::Display for RegistryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}

impl std::error::Error for RegistryError {}

impl From<RegistryError> for FixedError {
    fn from(error: RegistryError) -> Self {
        error.0
    }
}

rx! {
    /// A whole web URL with a plain host and path. Anything else in the text around it still goes through the guards.
    WEB_URL = concat!(
        r"(?<![A-Za-z0-9+./\\-])",
        r"[Hh][Tt][Tt][Pp][Ss]?://",
        r"(?:[A-Za-z0-9]+(?:-+[A-Za-z0-9]+)*(?:\.[A-Za-z0-9]+(?:-+[A-Za-z0-9]+)*)*",
        r"|\[(?:[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{1,4}){2,7}|[0-9A-Fa-f:]*::[0-9A-Fa-f:]*)\])",
        r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}))?",
        r"(?:/[A-Za-z0-9._~-]+)*/?",
        r#"(?=$|[\s)'"`\]}>,;|&?#])"#,
    )
}
rx! { LOCAL_PATH = r"/(?:home|Users)/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\" }
rx! { HOME_SEGMENT = r"/(?:home|Users)/[^/\\]" }
rx! {
    WIN_HOME =
        r#"[A-Za-z]:\\Users\\(?:[^\s/\\'"`<>|;,)\]}]+(?:\\[^\s'"`<>|;,)\]}]*)?)?"#
}
rx! {
    NON_REL_HOME = concat!(
        // `\K` lets the search for a scheme start only where a word starts, so a long word is read once.
        r"(?:(?<![A-Za-z0-9+.-])[0-9+.-]*+\K[A-Za-z][A-Za-z0-9+.-]*+://|(?<![\w.])-[A-Za-z]/",
        r"|(?<![\w.])(?<!:/)(?<!<repo>)(?<!<bmode>)(?<!<cwd>)(?:/|[?#]))",
        r#"[^\s'"`<>|;,)\]}]+"#,
    )
}
rx! { PEM_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----" }
rx! { PEM_END = r"-----END [A-Z ]*PRIVATE KEY-----" }
rx! {
    SECRET = concat!(
        r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|\bsk-[A-Za-z0-9_-]{20,}",
        r"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    )
}

const LOCAL_PATH_TOKEN: &str = "<local-path>";
const SECRET_TOKEN: &str = "<redacted-secret>";

/// Reports a GitHub, `sk-` or AWS key, or the start of a PEM private key.
#[must_use]
pub fn has_secret(text: &str) -> bool {
    SECRET.is_match(text, true)
}

/// Reports a home path: a Windows one, or a path outside a web URL with a `home/<name>` or `Users/<name>` part.
///
/// With `allow_relative`, a repo-relative path such as `docs/home/x/` is not a home path.
#[must_use]
pub fn has_local_path(text: &str, allow_relative: bool) -> bool {
    let Some(masked) = WEB_URL.replace(text, |_| Some(" ")) else {
        return true;
    };
    if !allow_relative && LOCAL_PATH.is_match(&masked, true) {
        return true;
    }
    WIN_HOME.is_match(&masked, true)
        || NON_REL_HOME.spans(&masked).is_none_or(|spans| {
            spans
                .into_iter()
                .any(|span| HOME_SEGMENT.is_match(&masked[span], true))
        })
}

/// Replaces every path that [`has_local_path`] finds with `allow_relative`, and keeps whole web URLs.
#[must_use]
pub fn redact_local_paths(text: &str) -> String {
    fn redact(segment: &str) -> Option<String> {
        let out = WIN_HOME.replace(segment, |_| Some(LOCAL_PATH_TOKEN))?;
        NON_REL_HOME.replace(&out, |found| {
            HOME_SEGMENT
                .is_match(found, true)
                .then_some(LOCAL_PATH_TOKEN)
        })
    }
    let outside_urls = || {
        let mut out = String::with_capacity(text.len());
        let mut last = 0;
        for url in WEB_URL.spans(text)? {
            out.push_str(&redact(&text[last..url.start])?);
            out.push_str(&text[url.clone()]);
            last = url.end;
        }
        out.push_str(&redact(&text[last..])?);
        Some(out)
    };
    outside_urls().unwrap_or_else(|| LOCAL_PATH_TOKEN.to_owned())
}

/// How [`Sanitizer::emit`] writes a payload.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Emit {
    /// Plain text. A string is written without quotes.
    Text,
    /// Indented JSON with sorted keys.
    Json,
    /// JSON on one line with sorted keys and no spaces.
    CompactJson,
}

/// Replaces known folders, secrets and home paths in everything a tool prints.
#[derive(Debug)]
pub struct Sanitizer {
    /// Whole-path patterns with their tokens, longest path first.
    roots: Vec<(usize, Rx, &'static str)>,
}

impl Sanitizer {
    /// Builds the rules for a repo (`<repo>`), a bmode folder (`<bmode>`) and more folders (`<cwd>`).
    ///
    /// Each folder is matched both as given and with its symlinks resolved. A longer name, such as
    /// `/srv/repo-old` for `/srv/repo`, is another path and stays.
    #[must_use]
    pub fn new(repo: Option<&Path>, bmode: Option<&Path>, extra: &[&Path]) -> Self {
        let named = repo
            .map(|path| (path, "<repo>"))
            .into_iter()
            .chain(bmode.map(|path| (path, "<bmode>")))
            .chain(extra.iter().map(|&path| (path, "<cwd>")));
        let mut seen: Vec<String> = Vec::new();
        let mut roots = Vec::new();
        for (path, token) in named {
            for raw in [resolve_lenient(path), path.to_path_buf()] {
                let text = raw.to_string_lossy();
                let clean = text.trim_end_matches(['/', '\\']);
                if clean.is_empty() || seen.iter().any(|known| known == clean) {
                    continue;
                }
                seen.push(clean.to_owned());
                let pattern = format!(r"(?<![\w.-]){}(?![\w-]|\.\w)", fancy_regex::escape(clean));
                roots.push((clean.chars().count(), Rx::new(&pattern), token));
            }
        }
        // A stable sort keeps the order above for paths of one length.
        roots.sort_by_key(|&(len, _, _)| std::cmp::Reverse(len));
        Self { roots }
    }

    /// Reports text that [`Self::clean`] would change.
    #[must_use]
    pub fn is_sensitive(&self, text: &str) -> bool {
        self.roots.iter().any(|(_, rx, _)| rx.is_match(text, true))
            || has_secret(text)
            || has_local_path(text, true)
    }

    /// Replaces known folders, then secrets, then home paths.
    #[must_use]
    pub fn clean(&self, text: &str) -> String {
        let secrets_out = || {
            let mut out = text.to_owned();
            for &(_, ref rx, token) in &self.roots {
                out = rx.replace(&out, |_| Some(token))?;
            }
            SECRET.replace(&out, |_| Some(SECRET_TOKEN))
        };
        secrets_out().map_or_else(|| SECRET_TOKEN.to_owned(), |out| redact_local_paths(&out))
    }

    /// Replaces the content of each diff line that holds a secret, a home path or a known folder.
    ///
    /// Every line of a private key goes, from its `BEGIN` line to its `END` line.
    #[must_use]
    pub fn redact_diff(&self, diff: &str) -> String {
        let mut out = String::with_capacity(diff.len());
        let mut in_pem = false;
        for line in lines_keep_ends(diff) {
            let body = line
                .strip_suffix("\r\n")
                .or_else(|| line.strip_suffix('\n'))
                .unwrap_or(line);
            let eol = &line[body.len()..];
            let header = ["--- ", "+++ ", "@@ "].iter().any(|h| body.starts_with(h));
            let Some(content) = body.strip_prefix(['-', '+', ' ']).filter(|_| !header) else {
                out.push_str(&self.clean(body));
                out.push_str(eol);
                continue;
            };
            let sensitive = if PEM_BEGIN.is_match(content, true) {
                in_pem = true;
                true
            } else if in_pem {
                in_pem = !PEM_END.is_match(content, false);
                true
            } else {
                self.is_sensitive(content)
            };
            if sensitive {
                out.push_str(&body[..1]);
                out.push_str("[REDACTED: sensitive content]");
                out.push_str(eol);
            } else {
                out.push_str(line);
            }
        }
        out
    }

    /// Cleans every string and key in a value. The text under a `diff` key goes through [`Self::redact_diff`].
    #[must_use]
    pub fn clean_value(&self, value: &Value) -> Value {
        match value {
            Value::String(text) => Value::String(self.clean(text)),
            Value::Array(items) => items.iter().map(|item| self.clean_value(item)).collect(),
            Value::Object(map) => Value::Object(
                map.iter()
                    .map(|(key, item)| {
                        let cleaned = match item {
                            Value::String(diff) if key == "diff" => {
                                Value::String(self.redact_diff(diff))
                            }
                            other => self.clean_value(other),
                        };
                        (self.clean(key), cleaned)
                    })
                    .collect(),
            ),
            Value::Null | Value::Bool(_) | Value::Number(_) => value.clone(),
        }
    }

    /// Writes one cleaned payload and a newline. Send everything that can hold user input through here.
    ///
    /// # Errors
    ///
    /// Returns the writer's error, such as a closed pipe or a full disk.
    pub fn emit(&self, mut out: impl Write, payload: &Value, form: Emit) -> io::Result<()> {
        let clean = self.clean_value(payload);
        let text = match (form, clean) {
            (Emit::Text, Value::String(text)) => text,
            (Emit::Text | Emit::Json, other) => dumps(&other, Style::SORTED),
            (Emit::CompactJson, other) => dumps(
                &other,
                Style {
                    layout: Layout::Compact,
                    ..Style::SORTED
                },
            ),
        };
        out.write_all(text.as_bytes())?;
        out.write_all(b"\n")?;
        out.flush()
    }
}
