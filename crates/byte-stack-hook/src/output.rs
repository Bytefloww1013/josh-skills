//! The limits on how much of a file or a command's output reaches the model at once.

use std::fs::File;
use std::io::{BufRead as _, BufReader};
use std::path::Path;

use byte_stack_core::hook::HookOutput;
use byte_stack_core::report::report_summary;
use serde_json::Value;

use crate::Context;
use crate::settings::{is_off, number};

/// The most bytes of a Bash result.
const OUTPUT_BYTES: usize = 8192;

/// The least that `HANDOFF_OUTPUT_AT` can set. A smaller result would be mostly the notice.
const LEAST_OUTPUT_BYTES: usize = 1024;

/// The most lines of one `Read`.
const READ_LINES: u64 = 300;

/// No text file is this large, and counting its lines would hold up the tool.
const MAX_FILE_BYTES: u64 = 50_000_000;

const NOT_TEXT: [&str; 9] = [
    "png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "pdf", "ipynb",
];

/// Cuts a long Bash result in the middle.
///
/// Both streams share the limit, and standard error keeps up to a quarter of it. Every other key of the result goes back
/// as it came. Claude Code runs `PostToolUse` only after a command that exits with 0, so a failed command's output is whole.
pub(crate) fn cap_bash_result(context: &Context<'_>) -> HookOutput {
    let (Some("Bash"), Some(result)) = (
        context.input.tool_name.as_deref(),
        &context.input.tool_response,
    ) else {
        return HookOutput::default();
    };
    let is_image = result.get("isImage") == Some(&Value::Bool(true));
    if is_image || is_off(context.env, "HANDOFF_OUTPUT_AT") {
        return HookOutput::default();
    }
    let cap = number(context.env, "HANDOFF_OUTPUT_AT")
        .and_then(|bytes| usize::try_from(bytes).ok())
        .unwrap_or(OUTPUT_BYTES)
        .max(LEAST_OUTPUT_BYTES);
    let text = |name: &str| result.get(name).and_then(Value::as_str).unwrap_or_default();
    let (out, err) = (text("stdout"), text("stderr"));
    if out.len() + err.len() <= cap {
        return HookOutput::default();
    }
    let out_room = cap - err.len().min(cap / 4);
    let err_room = cap - out.len().min(out_room);
    let mut capped = result.clone();
    for (name, text, room) in [("stdout", out, out_room), ("stderr", err, err_room)] {
        if text.len() > room {
            capped.insert(name.to_owned(), cut(text, room).into());
        }
    }
    HookOutput {
        updated_tool_output: Some(capped),
        ..HookOutput::default()
    }
}

/// Keeps the first three quarters and the last quarter of a text, with a note between them, in at most `room` bytes.
fn cut(text: &str, room: usize) -> String {
    let note = |bytes: usize| {
        format!(
            "\n[truncated by the handoff guard: {bytes} bytes cut from the middle; rerun it with the output sent to a \
             scratch file, then read slices of that file with rg, head, tail or sed -n]\n"
        )
    };
    let tail = room / 4;
    let mut head = room.saturating_sub(tail + note(text.len()).len());
    while !text.is_char_boundary(head) {
        head -= 1;
    }
    let mut tail = text.len() - tail;
    while !text.is_char_boundary(tail) {
        tail += 1;
    }
    format!("{}{}{}", &text[..head], note(tail - head), &text[tail..])
}

/// Limits a `Read`: a report gives its summary, and any other text file its first lines.
pub(crate) fn limit_read(context: &Context<'_>) -> HookOutput {
    let input = &context.input.tool_input;
    let (Some("Read"), Some(path)) = (context.input.tool_name.as_deref(), context.tool_file())
    else {
        return HookOutput::default();
    };
    let is_other = path
        .extension()
        .and_then(|name| name.to_str())
        .is_some_and(|name| NOT_TEXT.contains(&name.to_lowercase().as_str()));
    let is_set = |name: &str| input.get(name).is_some_and(|value| !value.is_null());
    if is_other || is_set("pages") {
        return HookOutput::default();
    }
    if !is_set("offset")
        && !is_set("limit")
        && let Some(report) = report_summary(&path, &context.cwd())
    {
        let (first, last) = (report.block.first, report.block.last);
        let text = format!(
            "The handoff guard narrowed this Read of a report to its ## Summary block (lines {first}-{last} of {}). Read \
             other sections with offset and limit.",
            report.lines.len()
        );
        return narrowed(
            context,
            text,
            &[
                ("offset", first.into()),
                ("limit", (last - first + 1).into()),
            ],
        );
    }
    let limit = input.get("limit").and_then(Value::as_u64);
    if is_off(context.env, "HANDOFF_OUTPUT_AT") || limit.is_some_and(|lines| lines <= READ_LINES) {
        return HookOutput::default();
    }
    let Some(total) = count_lines(&path) else {
        return HookOutput::default();
    };
    let start = input
        .get("offset")
        .and_then(Value::as_u64)
        .unwrap_or(1)
        .max(1);
    if (total + 1).saturating_sub(start) <= READ_LINES {
        return HookOutput::default();
    }
    let text = format!(
        "The handoff guard capped this Read at {READ_LINES} lines (the file has {total}). Search the file with Grep or rg, \
         then read the slice you need with offset and limit."
    );
    narrowed(context, text, &[("limit", READ_LINES.into())])
}

fn narrowed(context: &Context<'_>, text: String, changes: &[(&str, Value)]) -> HookOutput {
    let mut input = context.input.tool_input.clone();
    for (name, value) in changes {
        input.insert((*name).to_owned(), value.clone());
    }
    HookOutput {
        updated_input: Some(input),
        ..HookOutput::context(text)
    }
}

fn count_lines(path: &Path) -> Option<u64> {
    let meta = path.metadata().ok()?;
    if !meta.is_file() || meta.len() > MAX_FILE_BYTES {
        return None;
    }
    let mut reader = BufReader::with_capacity(65_536, File::open(path).ok()?);
    let (mut lines, mut is_open) = (0, false);
    loop {
        let bytes = reader.fill_buf().ok()?;
        let Some(last) = bytes.last() else {
            return Some(lines + u64::from(is_open));
        };
        is_open = *last != b'\n';
        lines += bytes
            .iter()
            .map(|&byte| u64::from(byte == b'\n'))
            .sum::<u64>();
        let length = bytes.len();
        reader.consume(length);
    }
}
