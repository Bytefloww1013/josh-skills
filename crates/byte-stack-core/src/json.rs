//! JSON text that matches Python's `json.dumps`, so digests and files stay the same across the two languages.

use std::fmt::Write as _;

use serde_json::Value;

/// How [`dumps`] writes a value.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Style {
    /// The white space between items.
    pub layout: Layout,
    /// Writes object keys in code-point order.
    pub sort_keys: bool,
    /// Keeps characters outside ASCII as they are. Python calls this `ensure_ascii=False`.
    pub unicode: bool,
}

/// The white space that [`dumps`] puts between items.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Layout {
    /// One line, with a space after `,` and `:`. This is Python's default.
    #[default]
    Spaced,
    /// One line without spaces.
    Compact,
    /// One item on each line, indented by two spaces for each level.
    Indented,
}

impl Style {
    /// `indent=2, sort_keys=True`, the style of every byte-stack file and `--json` output.
    pub const SORTED: Self = Self {
        layout: Layout::Indented,
        sort_keys: true,
        unicode: false,
    };
}

/// Writes a value as Python's `json.dumps` does.
#[must_use]
pub fn dumps(value: &Value, style: Style) -> String {
    let mut out = String::new();
    write_value(&mut out, value, style, 0);
    out
}

fn write_value(out: &mut String, value: &Value, style: Style, depth: usize) {
    match value {
        Value::String(text) => write_str(out, text, style.unicode),
        Value::Array(items) => {
            write_items(out, style, depth, ('[', ']'), items.iter(), |out, item| {
                write_value(out, item, style, depth + 1);
            });
        }
        Value::Object(map) => {
            let mut entries: Vec<_> = map.iter().collect();
            if style.sort_keys {
                entries.sort_by_key(|&(key, _)| key);
            }
            let colon = if style.layout == Layout::Compact {
                ":"
            } else {
                ": "
            };
            write_items(
                out,
                style,
                depth,
                ('{', '}'),
                entries.into_iter(),
                |out, (key, item)| {
                    write_str(out, key, style.unicode);
                    out.push_str(colon);
                    write_value(out, item, style, depth + 1);
                },
            );
        }
        Value::Null | Value::Bool(_) | Value::Number(_) => out.push_str(&value.to_string()),
    }
}

fn write_items<T>(
    out: &mut String,
    style: Style,
    depth: usize,
    (open, close): (char, char),
    items: impl ExactSizeIterator<Item = T>,
    mut write: impl FnMut(&mut String, T),
) {
    out.push(open);
    let empty = items.len() == 0;
    for (index, item) in items.enumerate() {
        if index > 0 {
            out.push(',');
        }
        if style.layout == Layout::Indented {
            new_line(out, depth + 1);
        } else if index > 0 && style.layout == Layout::Spaced {
            out.push(' ');
        }
        write(out, item);
    }
    if style.layout == Layout::Indented && !empty {
        new_line(out, depth);
    }
    out.push(close);
}

fn new_line(out: &mut String, depth: usize) {
    out.push('\n');
    out.extend(std::iter::repeat_n("  ", depth));
}

fn write_str(out: &mut String, text: &str, unicode: bool) {
    out.push('"');
    for ch in text.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            ch if ch < ' ' || (!unicode && !(' '..='~').contains(&ch)) => {
                for unit in ch.encode_utf16(&mut [0; 2]) {
                    // Writing to a String cannot fail.
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
            ch => out.push(ch),
        }
    }
    out.push('"');
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::{Layout, Style, dumps};

    // Every expected text here comes from Python 3's json.dumps.
    #[test]
    fn matches_python_output() {
        let value = json!({"b": [1, {"x": null}], "a": "é😀\u{7f}\n", "e": [], "o": {}});
        assert_eq!(
            dumps(&value, Style::SORTED),
            "{\n  \"a\": \"\\u00e9\\ud83d\\ude00\\u007f\\n\",\n  \"b\": [\n    1,\n    {\n      \"x\": null\n    }\n  ],\n  \"e\": [],\n  \"o\": {}\n}"
        );
        assert_eq!(
            dumps(&json!(["", "a", {"k": 1}]), Style::default()),
            r#"["", "a", {"k": 1}]"#
        );
        let compact = Style {
            layout: Layout::Compact,
            unicode: true,
            ..Style::default()
        };
        assert_eq!(dumps(&json!({"k": ["é", 2]}), compact), r#"{"k":["é",2]}"#);
    }
}
