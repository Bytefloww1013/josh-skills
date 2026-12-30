//! JSON text with the bytes that Python's `json.dumps` writes.

use byte_stack_core::json::{Layout, Style, dumps};
use serde_json::json;

#[test]
fn every_layout_matches_python() {
    let value = json!({"b": [1, -2, 1.5, true, null], "a": {"é": "\u{1f600}\u{7f}\"\\\n\u{1}"}, "e": [], "o": {}});
    let spaced = r#"{"b": [1, -2, 1.5, true, null], "a": {"\u00e9": "\ud83d\ude00\u007f\"\\\n\u0001"}, "e": [], "o": {}}"#;
    assert_eq!(dumps(&value, Style::default()), spaced);
    let compact = Style {
        layout: Layout::Compact,
        sort_keys: true,
        unicode: true,
    };
    let text = "{\"a\":{\"é\":\"\u{1f600}\u{7f}\\\"\\\\\\n\\u0001\"},\"b\":[1,-2,1.5,true,null],\"e\":[],\"o\":{}}";
    assert_eq!(dumps(&value, compact), text);
    let indented = "{\n  \"a\": [\n    1\n  ],\n  \"e\": []\n}";
    assert_eq!(dumps(&json!({"e": [], "a": [1]}), Style::SORTED), indented);
}
