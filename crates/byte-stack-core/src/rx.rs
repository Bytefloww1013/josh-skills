//! Python-compatible patterns with look-around, and text helpers that match Python's `str` methods.

use std::ops::Range;

use fancy_regex::{Regex, RegexBuilder};

/// A compiled pattern. A pattern is source text, so one that does not compile is a bug and panics.
#[derive(Debug)]
pub struct Rx(Regex);

/// Writes Python's character classes out.
///
/// Python's classes differ: U+001C to U+001F are spaces, and only letters, numbers and `_` are word characters.
/// The pattern must be source text without an escaped backslash before one of these letters.
fn python_classes(pattern: &str) -> String {
    pattern
        .replace(r"\s", r"[\s\x1c-\x1f]")
        .replace(r"\S", r"[^\s\x1c-\x1f]")
        .replace(r"\b", r"(?:(?<=\w)(?!\w)|(?<!\w)(?=\w))")
        .replace(r"\w", r"[\p{L}\p{N}_]")
}

impl Rx {
    /// Compiles a pattern with Python's character classes.
    ///
    /// # Panics
    ///
    /// Panics when the pattern is not valid, because a pattern is a part of the source.
    #[must_use]
    pub fn new(pattern: &str) -> Self {
        Self::build(&python_classes(pattern))
    }

    /// Compiles a pattern with a literal text, such as a path, between its two parts.
    ///
    /// # Panics
    ///
    /// Panics when a part is not valid, because a pattern is a part of the source.
    #[must_use]
    pub fn around(before: &str, literal: &str, after: &str) -> Self {
        // The escaped text can hold `\b` or `\s`, so the classes are changed only in the two parts.
        Self::build(&format!(
            "{}{}{}",
            python_classes(before),
            fancy_regex::escape(literal),
            python_classes(after)
        ))
    }

    fn build(pattern: &str) -> Self {
        // The default limit turns a long input into an error, and Python has no such limit.
        let built = RegexBuilder::new(pattern)
            .backtrack_limit(usize::MAX)
            .build();
        Self(built.expect("a pattern in this crate is valid"))
    }

    /// Reports a match. `on_fault` is the answer when the engine gives up, so each guard picks its safe side.
    #[must_use]
    pub fn is_match(&self, text: &str, on_fault: bool) -> bool {
        self.0.is_match(text).unwrap_or(on_fault)
    }

    /// Returns every match in order, or `None` when the engine gives up.
    #[must_use]
    pub fn spans(&self, text: &str) -> Option<Vec<Range<usize>>> {
        self.0
            .find_iter(text)
            .map(|found| found.map(|m| m.range()).ok())
            .collect()
    }

    /// Returns the place of each group in every match, or `None` when the engine gives up. Group 0 is the whole match.
    #[must_use]
    pub fn all_groups(&self, text: &str) -> Option<Vec<Vec<Option<Range<usize>>>>> {
        self.0
            .captures_iter(text)
            .map(|found| {
                let found = found.ok()?;
                Some(found.iter().map(|group| group.map(|m| m.range())).collect())
            })
            .collect()
    }

    /// Returns the first match and its groups. The whole match is group 0. An engine fault counts as no match.
    #[must_use]
    pub fn groups<'t>(&self, text: &'t str) -> Option<Vec<Option<&'t str>>> {
        let found = self.0.captures(text).ok().flatten()?;
        Some(
            found
                .iter()
                .map(|group| group.map(|m| m.as_str()))
                .collect(),
        )
    }

    /// Replaces every match that `pick` gives a text for. Returns `None` when the engine gives up.
    #[must_use]
    pub fn replace(
        &self,
        text: &str,
        pick: impl Fn(&str) -> Option<&'static str>,
    ) -> Option<String> {
        let mut out = String::with_capacity(text.len());
        let mut last = 0;
        for span in self.spans(text)? {
            let found = &text[span.clone()];
            out.push_str(&text[last..span.start]);
            out.push_str(pick(found).unwrap_or(found));
            last = span.end;
        }
        out.push_str(&text[last..]);
        Some(out)
    }
}

/// Declares a lazily compiled pattern.
#[macro_export]
macro_rules! rx {
    ($(#[$meta:meta])* $vis:vis $name:ident = $pattern:expr) => {
        $(#[$meta])*
        $vis static $name: std::sync::LazyLock<$crate::rx::Rx> =
            std::sync::LazyLock::new(|| $crate::rx::Rx::new($pattern));
    };
}
pub use rx;

/// Turns every line end into `\n`, as Python does when it reads a text file.
#[must_use]
pub fn unix_line_ends(text: String) -> String {
    if text.contains('\r') {
        text.replace("\r\n", "\n").replace('\r', "\n")
    } else {
        text
    }
}

/// Splits like Python's `str.splitlines(keepends=True)`.
#[must_use]
pub fn lines_keep_ends(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((at, ch)) = chars.next() {
        if !is_line_break(ch) {
            continue;
        }
        let mut end = at + ch.len_utf8();
        if ch == '\r' && chars.next_if(|&(_, next)| next == '\n').is_some() {
            end += 1;
        }
        lines.push(&text[start..end]);
        start = end;
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Splits like Python's `str.splitlines()`.
#[must_use]
pub fn lines(text: &str) -> Vec<&str> {
    lines_keep_ends(text)
        .into_iter()
        .map(|line| line.trim_end_matches(is_line_break))
        .collect()
}

/// Reports a character that ends a line for Python's `str.splitlines()`.
#[must_use]
pub const fn is_line_break(ch: char) -> bool {
    matches!(
        ch,
        '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

/// Trims like Python's `str.strip()`, which also takes the four ASCII separators.
#[must_use]
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// Matches Python's `str.isspace()` for one character.
#[must_use]
pub fn is_space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\x1c'..='\x1f')
}

/// Matches Python's `str.isprintable()` closely enough for output: no control, format or line characters.
#[must_use]
pub fn is_printable(text: &str) -> bool {
    text.chars().all(|ch| {
        ch == ' '
            || !(ch.is_control()
                || ch.is_whitespace()
                || matches!(ch,
                    '\u{ad}' | '\u{600}'..='\u{605}' | '\u{61c}' | '\u{6dd}' | '\u{70f}' | '\u{180e}'
                    | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{206f}'
                    | '\u{e000}'..='\u{f8ff}' | '\u{feff}' | '\u{fff0}'..='\u{fffb}' | '\u{fffe}' | '\u{ffff}'
                    | '\u{e0000}'..='\u{10ffff}'))
    })
}

#[cfg(test)]
mod tests {
    use super::{is_printable, lines, lines_keep_ends, strip};

    #[test]
    fn lines_split_where_python_splits() {
        assert_eq!(lines("a\r\nb\rc\x0bd\u{2028}e"), ["a", "b", "c", "d", "e"]);
        assert_eq!(lines_keep_ends("a\r\n\nb"), ["a\r\n", "\n", "b"]);
        assert_eq!(lines(""), [""; 0]);
    }

    #[test]
    fn strip_and_printable_treat_separators_as_python_does() {
        assert_eq!(strip("\x1c a\u{a0}"), "a");
        assert!(is_printable("caf\u{e9} x"));
        assert!(!is_printable("a\u{202e}b"));
        assert!(!is_printable("a\tb"));
    }
}
