//! The YAML scalars that fit on one line of frontmatter.

use crate::rx::strip;

/// One value of a `key: value` line, without its quotes, escapes and comment.
///
/// Quotes matter to a reader of booleans: YAML reads `"false"` as text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Scalar<'t> {
    /// Text without quotes. It is empty when the line holds no value.
    Plain(&'t str),
    /// Text in single or double quotes.
    Quoted(String),
}

impl Scalar<'_> {
    /// Returns the text.
    #[must_use]
    pub fn as_str(&self) -> &str {
        match self {
            Self::Plain(text) => text,
            Self::Quoted(text) => text,
        }
    }
}

/// Reads one value and the comment after it.
///
/// `None` means that the value is not a scalar on one line: a quoted text without its end, with a bad escape or with
/// text after it, a list, a map, a block text, an anchor, an alias or a tag, or a plain text that YAML refuses.
#[must_use]
pub fn parse_scalar(value: &str) -> Option<Scalar<'_>> {
    let value = strip(value);
    let (text, rest) = if let Some(rest) = value.strip_prefix('"') {
        double_quoted(rest)?
    } else if let Some(rest) = value.strip_prefix('\'') {
        single_quoted(rest)?
    } else {
        return plain(value).map(Scalar::Plain);
    };
    // Only a comment can follow the closing quote, with a space or a tab before it.
    let is_end = rest.is_empty() || (rest.starts_with(BLANKS) && uncommented(rest).is_empty());
    is_end.then_some(Scalar::Quoted(text))
}

/// The characters that YAML takes as space inside a line.
const BLANKS: [char; 2] = [' ', '\t'];

/// Cuts a comment, which starts at a `#` that is first or follows a blank, and the space before it.
fn uncommented(value: &str) -> &str {
    let end = value
        .match_indices('#')
        .map(|(at, _)| at)
        .find(|&at| at == 0 || value[..at].ends_with(BLANKS));
    strip(&value[..end.unwrap_or(value.len())])
}

fn plain(value: &str) -> Option<&str> {
    let text = uncommented(value);
    let is_marker = |mark: char| {
        text.strip_prefix(mark)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with(BLANKS))
    };
    let is_other = text.starts_with(|first| "[]{},&*!|>%@`".contains(first))
        || ['-', '?', ':'].into_iter().any(is_marker)
        || text.ends_with(':')
        || text.contains(": ")
        || text.contains(":\t");
    (!is_other).then_some(text)
}

/// Decodes the text up to the closing `'`. Returns it with the text after that quote.
fn single_quoted(mut rest: &str) -> Option<(String, &str)> {
    let mut decoded = String::new();
    loop {
        let (part, after) = rest.split_once('\'')?;
        decoded.push_str(part);
        let Some(next) = after.strip_prefix('\'') else {
            return Some((decoded, after));
        };
        decoded.push('\'');
        rest = next;
    }
}

/// Decodes the text up to the closing `"`. Returns it with the text after that quote.
fn double_quoted(mut rest: &str) -> Option<(String, &str)> {
    let mut decoded = String::new();
    loop {
        let (part, after) = rest.split_at(rest.find(['"', '\\'])?);
        if part.contains(|ch| ch < ' ' && ch != '\t') {
            return None;
        }
        decoded.push_str(part);
        if let Some(after) = after.strip_prefix('"') {
            return Some((decoded, after));
        }
        let (ch, after) = escape(&after[1..])?;
        decoded.push(ch);
        rest = after;
    }
}

/// Decodes one escape, from the character after its `\`. Returns it with the text after the escape.
fn escape(text: &str) -> Option<(char, &str)> {
    let mut chars = text.chars();
    let kind = chars.next()?;
    let rest = chars.as_str();
    let ch = match kind {
        '0' => '\0',
        'a' => '\x07',
        'b' => '\x08',
        't' | '\t' => '\t',
        'n' => '\n',
        'v' => '\x0b',
        'f' => '\x0c',
        'r' => '\r',
        'e' => '\x1b',
        ' ' | '"' | '/' | '\\' => kind,
        'N' => '\u{85}',
        '_' => '\u{a0}',
        'L' => '\u{2028}',
        'P' => '\u{2029}',
        'x' => return code_point(rest, 2),
        'u' => return code_point(rest, 4).or_else(|| surrogate_pair(rest)),
        'U' => return code_point(rest, 8),
        _ => return None,
    };
    Some((ch, rest))
}

fn hex(text: &str, digits: usize) -> Option<(u32, &str)> {
    let (code, rest) = text.split_at_checked(digits)?;
    // `from_str_radix` also accepts a sign.
    let is_hex = code.bytes().all(|byte| byte.is_ascii_hexdigit());
    Some((u32::from_str_radix(code, 16).ok().filter(|_| is_hex)?, rest))
}

fn code_point(text: &str, digits: usize) -> Option<(char, &str)> {
    let (code, rest) = hex(text, digits)?;
    Some((char::from_u32(code)?, rest))
}

/// Decodes the two `\u` escapes that JSON writes for one character above U+FFFF.
fn surrogate_pair(text: &str) -> Option<(char, &str)> {
    let (high, rest) = hex(text, 4)?;
    let (low, rest) = hex(rest.strip_prefix("\\u")?, 4)?;
    let units = [u16::try_from(high).ok()?, u16::try_from(low).ok()?];
    let ch = char::decode_utf16(units).next()?.ok()?;
    Some((ch, rest))
}
