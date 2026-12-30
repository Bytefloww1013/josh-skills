//! The YAML scalars that fit on one line of frontmatter.

use crate::rx::strip;

/// One value of a `key: value` line, without its quotes, escapes and comment.
///
/// Quotes matter to a reader of booleans: YAML reads `"false"` as text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Scalar<'t> {
    /// Text without quotes. It is empty when the line holds no value.
    Plain(&'t str),
    /// Text in single quotes, or in double quotes with nothing that JSON lacks.
    Quoted(String),
    /// Text in double quotes with a tab or an escape that YAML has and JSON lacks, such as `\x41`.
    YamlQuoted(String),
}

impl Scalar<'_> {
    /// Returns the text.
    #[must_use]
    pub fn as_str(&self) -> &str {
        match self {
            Self::Plain(text) => text,
            Self::Quoted(text) | Self::YamlQuoted(text) => text,
        }
    }
}

/// Why a value is not a scalar on one line. Each reader decides what it does with such a value.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BadScalar {
    /// A value without quotes that YAML refuses or reads as something else: a list, a map, a block text, an anchor, an
    /// alias, a tag, or a text with `: ` in it.
    NotPlain,
    /// A quoted text without its end, with a bad escape or with text after it.
    Broken,
}

/// Reads one value and the comment after it.
///
/// # Errors
///
/// Returns a [`BadScalar`] for a value that is not a scalar on one line.
pub fn parse_scalar(value: &str) -> Result<Scalar<'_>, BadScalar> {
    let value = strip(value);
    if let Some(rest) = value.strip_prefix('"') {
        return double_quoted(rest).ok_or(BadScalar::Broken);
    }
    let Some(rest) = value.strip_prefix('\'') else {
        return plain(value).map(Scalar::Plain).ok_or(BadScalar::NotPlain);
    };
    single_quoted(rest)
        .map(Scalar::Quoted)
        .ok_or(BadScalar::Broken)
}

/// Reports whether only a comment follows a closing quote, with a blank before it.
fn is_end(rest: &str) -> bool {
    rest.is_empty() || (rest.starts_with(BLANKS) && uncommented(rest).is_empty())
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

/// Decodes the text after an opening `'`, up to the end of the value.
fn single_quoted(mut rest: &str) -> Option<String> {
    let mut decoded = String::new();
    loop {
        let (part, after) = rest.split_once('\'')?;
        decoded.push_str(part);
        let Some(next) = after.strip_prefix('\'') else {
            return is_end(after).then_some(decoded);
        };
        decoded.push('\'');
        rest = next;
    }
}

/// Decodes the text after an opening `"`, up to the end of the value.
fn double_quoted(mut rest: &str) -> Option<Scalar<'static>> {
    let mut decoded = String::new();
    let mut is_json = true;
    loop {
        let (part, after) = rest.split_at(rest.find(['"', '\\'])?);
        if part.contains(|ch| ch < ' ' && ch != '\t') {
            return None;
        }
        is_json &= !part.contains('\t');
        decoded.push_str(part);
        if let Some(after) = after.strip_prefix('"') {
            let kind = if is_json {
                Scalar::Quoted
            } else {
                Scalar::YamlQuoted
            };
            return is_end(after).then(|| kind(decoded));
        }
        let after = &after[1..];
        is_json &= after.starts_with(['"', '\\', '/', 'b', 'f', 'n', 'r', 't', 'u']);
        let (ch, after) = escape(after)?;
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
