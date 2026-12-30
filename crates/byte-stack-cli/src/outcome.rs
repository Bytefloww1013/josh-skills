//! What a tool gives back.

use byte_stack_core::json::{Layout, Style, dumps};
use byte_stack_core::safety::FixedError;
use serde_json::Value;

/// Writes JSON like Python's `json.dumps(value, indent=2)`: keys stay in the order in which they were added.
pub(crate) fn plain_json(value: &Value) -> String {
    let style = Style {
        layout: Layout::Indented,
        sort_keys: false,
        unicode: false,
    };
    dumps(value, style)
}

/// A tool's whole output and its exit code.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Outcome {
    /// The exit code. 2 means that the tool could not answer.
    pub code: i32,
    /// The bytes for standard output.
    pub out: Vec<u8>,
    /// The bytes for standard error.
    pub err: Vec<u8>,
}

impl Outcome {
    /// Prints text and ends with 0.
    pub(crate) fn printed(text: impl Into<Vec<u8>>) -> Self {
        Self {
            out: text.into(),
            ..Self::default()
        }
    }

    /// Prints the usage as an error.
    pub(crate) fn usage(text: &str) -> Self {
        Self {
            code: 2,
            err: text.as_bytes().to_vec(),
            ..Self::default()
        }
    }

    /// Prints one line of fixed text and ends with 2.
    pub(crate) fn failed(tool: &str, error: &FixedError) -> Self {
        Self::usage(&format!("{tool}: {error}\n"))
    }

    pub(crate) fn with_code(self, code: i32) -> Self {
        Self { code, ..self }
    }

    pub(crate) fn with_err(self, text: impl Into<Vec<u8>>) -> Self {
        Self {
            err: text.into(),
            ..self
        }
    }
}
