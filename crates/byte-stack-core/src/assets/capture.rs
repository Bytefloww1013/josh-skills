//! Turns a checked JSON payload into a playbook file, and plans the write to a repo.

use std::fmt::Write as _;
use std::ops::Range;

use serde_json::{Map, Value};

use super::markdown::{Frontmatter, Kind, parse_frontmatter, validate_key};
use crate::fs_safe::sha256_hex;
use crate::json::{Style, dumps};
use crate::rx::{is_line_break, is_space, lines, lines_keep_ends, rx, strip};
use crate::safety::{FixedError, SafeLabel, has_local_path, has_secret};

/// The version of the payload and of the file's frontmatter.
pub const SCHEMA_VERSION: i64 = 1;
const MANAGED_BY: &str = "byte-stack/capture";

rx! { KEY = r"\A[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*\.md\z" }
rx! { ITEM = r"\A(?:[0-9]+\.|-|\*)\s+\S" }

/// The limits of one list field.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ListSpec {
    /// The field's name.
    pub field: &'static str,
    /// How many items the list can have.
    pub items: Range<usize>,
    /// How many characters an item can have.
    pub chars: Range<usize>,
}

/// The rules of a payload. `references/capture-payload.schema.json` states the same ones.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PayloadRules {
    /// The fields that a payload can have.
    pub allowed: [&'static str; 9],
    /// The fields that every payload has.
    pub required: [&'static str; 6],
    /// The list fields.
    pub lists: [ListSpec; 4],
}

impl PayloadRules {
    /// Returns the rules that [`validate_payload`] uses.
    #[must_use]
    pub const fn new() -> Self {
        const fn list(field: &'static str, items: Range<usize>, chars: Range<usize>) -> ListSpec {
            ListSpec {
                field,
                items,
                chars,
            }
        }
        Self {
            allowed: [
                "schema_version",
                "kind",
                "key",
                "title",
                "use_when",
                "prerequisites",
                "steps",
                "verification",
                "guardrails",
            ],
            required: [
                "schema_version",
                "kind",
                "key",
                "title",
                "steps",
                "verification",
            ],
            lists: [
                list("prerequisites", 0..11, 3..241),
                list("steps", 1..16, 5..401),
                list("verification", 1..11, 3..241),
                list("guardrails", 0..11, 3..241),
            ],
        }
    }
}

impl Default for PayloadRules {
    fn default() -> Self {
        Self::new()
    }
}

/// Collects fixed-text problems. A message can name a field of this format, but never repeats a value.
#[derive(Default)]
struct Problems(Vec<FixedError>);

impl Problems {
    fn add(&mut self, message: &'static str) {
        self.0.push(FixedError::new(message));
    }

    fn at(&mut self, label: &str, message: &'static str) {
        let message = SafeLabel::new(label).map_or(FixedError::new(message), |label| {
            FixedError::labelled("", &label, message)
        });
        self.0.push(message);
    }

    fn missing(&mut self, field: &'static str) {
        let message = FixedError::new("missing required field: ");
        self.0.push(message.joined(&FixedError::new(field)));
    }

    fn unknown(&mut self, what: &'static str, name: &str) {
        let name = SafeLabel::new(name).map_or(FixedError::new(""), |label| {
            FixedError::labelled(": ", &label, "")
        });
        self.0.push(FixedError::new(what).joined(&name));
    }

    /// Adds `<label><before><min>..<max><after>`, where `limits` ends one past the largest number.
    fn range(
        &mut self,
        label: &str,
        before: &'static str,
        limits: &Range<usize>,
        after: &'static str,
    ) {
        let number = |value: usize| i64::try_from(value).unwrap_or(i64::MAX);
        let text = FixedError::counted(before, number(limits.start), "..").joined(
            &FixedError::counted("", number(limits.end.saturating_sub(1)), after),
        );
        let label = SafeLabel::new(label).map_or(FixedError::new(""), |label| {
            FixedError::labelled("", &label, "")
        });
        self.0.push(label.joined(&text));
    }

    fn safety(&mut self, label: &str, text: &str) {
        if has_local_path(text, false) {
            self.at(label, " must not contain a machine-local home path");
        }
        if has_secret(text) {
            self.at(label, " appears to contain a secret or credential");
        }
    }

    fn text(&mut self, label: &str, value: &Value, chars: &Range<usize>, no_dashes: bool) {
        let Some(text) = value.as_str() else {
            return self.at(label, " must be a string");
        };
        if text.contains(is_line_break) {
            return self.at(label, " must be a single line");
        }
        let trimmed = strip(text);
        if trimmed.is_empty() {
            return self.at(label, " must not be empty");
        }
        if trimmed == "---" || (no_dashes && text.contains("---")) {
            self.at(label, " must not contain frontmatter delimiter '---'");
        }
        if trimmed.chars().count() < chars.start || text.chars().count() >= chars.end {
            self.range(label, " length must be ", chars, " characters");
        }
        self.safety(label, text);
    }
}

fn capture_kind(name: Option<&str>) -> Option<Kind> {
    Kind::parse(name?).filter(|kind| kind.is_markdown_only())
}

/// Checks a payload and returns every problem. An empty list means that [`render_playbook`] can use it.
#[must_use]
pub fn validate_payload(data: &Value) -> Vec<FixedError> {
    let mut problems = Problems::default();
    let Some(data) = data.as_object() else {
        problems.add("payload must be a JSON object");
        return problems.0;
    };
    let rules = PayloadRules::new();
    for name in data
        .keys()
        .filter(|name| !rules.allowed.contains(&name.as_str()))
    {
        problems.unknown("unknown payload field", name);
    }
    for field in rules
        .required
        .iter()
        .filter(|field| !data.contains_key(**field))
    {
        problems.missing(field);
    }
    // A number such as 1.0 is no integer here.
    if data
        .get("schema_version")
        .is_some_and(|version| version.as_i64() != Some(SCHEMA_VERSION))
    {
        problems.add("schema_version must be integer 1");
    }
    let kind = capture_kind(data.get("kind").and_then(Value::as_str));
    if data.contains_key("kind") && kind.is_none() {
        problems.add("kind must be one of: playbooks, workflows");
    }
    if let Some(key) = data.get("key") {
        match key.as_str() {
            Some(key) => check_key(&mut problems, "key", kind, key),
            None => problems.add("key must be a string"),
        }
    }
    if let Some(title) = data.get("title") {
        problems.text("title", title, &(3..81), true);
    }
    match data.get("use_when") {
        Some(text) => problems.text("use_when", text, &(10..201), true),
        None if kind == Some(Kind::Playbooks) => {
            problems.add("use_when is required when kind is 'playbooks'");
        }
        None => {}
    }
    for ListSpec {
        field,
        items,
        chars,
    } in rules.lists
    {
        let Some(value) = data.get(field) else {
            continue;
        };
        let Some(list) = value.as_array() else {
            problems.at(field, " must be an array of strings");
            continue;
        };
        if !items.contains(&list.len()) {
            problems.range(field, " must contain ", &items, " item(s)");
        }
        for item in list {
            problems.text(field, item, &chars, false);
        }
    }
    problems.0
}

fn check_key(problems: &mut Problems, label: &str, kind: Option<Kind>, key: &str) {
    if !(4..=120).contains(&key.chars().count()) || !KEY.is_match(key, false) {
        problems.at(
            label,
            " must be a lowercase kebab-case path ending in .md (4..120 chars)",
        );
    } else if let Err(error) = validate_key(kind.unwrap_or(Kind::Playbooks), key) {
        problems.0.push(error);
    }
}

/// Writes a value so that [`parse_frontmatter`] reads the same text back.
fn frontmatter_value(value: &str) -> String {
    let quote = value.is_empty()
        || value != strip(value)
        || value.contains(": ")
        || value.contains(" #")
        || value.ends_with(':')
        || value.starts_with(|ch| "\"'[{>|!&*?-%@#".contains(ch));
    if quote {
        let style = Style {
            unicode: true,
            ..Style::default()
        };
        dumps(&Value::from(value), style)
    } else {
        value.to_owned()
    }
}

/// Splits off the `content-sha256` line. Returns the rest of the text, and the line's value.
fn split_hash_line(text: &str) -> (String, Option<String>) {
    let rows = lines_keep_ends(text);
    let bare = |row: &str| row.trim_end_matches(['\r', '\n']).to_owned();
    let is_fence = |row: &&str| bare(row) == "---";
    let end = match rows.first() {
        Some(first) if is_fence(first) => rows[1..].iter().position(is_fence),
        _ => None,
    };
    let Some(end) = end else {
        return (text.to_owned(), None);
    };
    let hash_at = rows[1..=end].iter().position(|row| {
        !row.starts_with([' ', '\t', '-'])
            && row
                .split_once(':')
                .is_some_and(|(key, _)| strip(key) == "content-sha256")
    });
    let Some(at) = hash_at.map(|at| at + 1) else {
        return (text.to_owned(), None);
    };
    let stored = rows[at]
        .split_once(':')
        .map(|(_, hash)| strip(hash).to_owned());
    let rest = [&rows[..at], &rows[at + 1..]].concat().concat();
    (rest, stored)
}

/// Reports a file whose `content-sha256` line matches the rest of it.
fn has_valid_hash(text: &str) -> bool {
    let (rest, stored) = split_hash_line(text);
    stored.is_some_and(|stored| stored == sha256_hex(rest.as_bytes()))
}

/// Writes a payload as Markdown, with a hash that shows later edits by hand.
///
/// # Errors
///
/// Returns a [`FixedError`] when the payload does not pass [`validate_payload`].
pub fn render_playbook(payload: &Value) -> Result<String, FixedError> {
    if let Some(problem) = validate_payload(payload).into_iter().next() {
        return Err(problem);
    }
    let empty = Map::new();
    let payload = payload.as_object().unwrap_or(&empty);
    let text = |field: &str| payload.get(field).and_then(Value::as_str).map(strip);
    let items = |field: &str| -> Vec<&str> {
        let list = payload.get(field).and_then(Value::as_array);
        list.into_iter()
            .flatten()
            .filter_map(|item| item.as_str().map(strip))
            .collect()
    };
    let kind = text("kind").unwrap_or_default();
    let key = text("key").unwrap_or_default();
    let mut head = format!("---\nschema-version: {SCHEMA_VERSION}\nkind: {kind}\nkey: {key}\n");
    if let Some(trigger) = text("use_when") {
        let _ = writeln!(head, "use-when: {}", frontmatter_value(trigger));
    }
    let _ = writeln!(head, "managed-by: {MANAGED_BY}");
    let mut body = format!("---\n\n# {}\n", text("title").unwrap_or_default());
    for (heading, field) in [
        ("Prerequisites", "prerequisites"),
        ("Steps", "steps"),
        ("Verification", "verification"),
        ("Guardrails", "guardrails"),
    ] {
        let list = items(field);
        if list.is_empty() {
            continue;
        }
        let _ = writeln!(body, "\n## {heading}\n");
        for (at, item) in list.into_iter().enumerate() {
            if field == "steps" {
                let _ = writeln!(body, "{}. {item}", at + 1);
            } else {
                let _ = writeln!(body, "- {item}");
            }
        }
    }
    let hash = sha256_hex(format!("{head}{body}").as_bytes());
    let rendered = format!("{head}content-sha256: {hash}\n{body}");
    if parse_frontmatter(&rendered)?.get("use-when") != text("use_when") {
        return Err(FixedError::new(
            "rendered frontmatter failed round-trip check",
        ));
    }
    Ok(rendered)
}

/// Returns the list items below a heading, or `None` when the heading is missing.
fn section_items(rows: &[&str], heading: &str) -> Option<usize> {
    let start = rows.iter().position(|row| *row == heading)? + 1;
    let section = rows[start..]
        .iter()
        .take_while(|row| !row.starts_with("## "));
    Some(section.filter(|row| ITEM.is_match(row, false)).count())
}

/// Checks a captured playbook or workflow file, and returns every problem.
#[must_use]
pub fn validate_playbook_text(
    text: &str,
    expected_kind: Option<Kind>,
    expected_key: Option<&str>,
) -> Vec<FixedError> {
    let front = match parse_frontmatter(text) {
        Ok(front) => front,
        Err(error) => return vec![error],
    };
    let mut problems = Problems::default();
    if front.meta.is_empty() {
        problems.add("missing YAML frontmatter");
        return problems.0;
    }
    check_meta(&mut problems, &front, expected_kind, expected_key);
    if !has_valid_hash(text) {
        problems.add("content-sha256 does not match the file (it was edited by hand or corrupted)");
    }
    let rows = lines(&front.body);
    let first = rows.iter().find(|row| !strip(row).is_empty());
    let is_title = |row: &&str| {
        row.strip_prefix("# ")
            .is_some_and(|title| title.starts_with(|ch| !is_space(ch)))
    };
    if !first.is_some_and(is_title) {
        problems.add("body must begin with an H1 heading (# Title)");
    }
    match section_items(&rows, "## Steps") {
        None => problems.add("missing '## Steps' section"),
        Some(0) => problems.add("'## Steps' section must contain at least one item"),
        Some(_) => {}
    }
    match section_items(&rows, "## Verification") {
        None => problems.add("missing '## Verification' section"),
        Some(0) => problems.add("'## Verification' section must contain at least one item"),
        Some(_) => {}
    }
    problems.safety("body", &front.body);
    problems.0
}

fn check_meta(
    problems: &mut Problems,
    front: &Frontmatter,
    expected_kind: Option<Kind>,
    expected_key: Option<&str>,
) {
    const KNOWN: [&str; 6] = [
        "schema-version",
        "kind",
        "key",
        "use-when",
        "managed-by",
        "content-sha256",
    ];
    for name in front
        .meta
        .keys()
        .filter(|name| !KNOWN.contains(&name.as_str()))
    {
        problems.unknown("unknown frontmatter key", name);
    }
    if front.get("schema-version") != Some("1") {
        problems.add("frontmatter schema-version must be '1'");
    }
    let kind = capture_kind(front.get("kind"));
    if kind.is_none() {
        problems.add("frontmatter kind must be one of: playbooks, workflows");
    } else if expected_kind.is_some() && kind != expected_kind {
        problems.add("frontmatter kind does not match the file's folder");
    }
    let key = front.get("key").unwrap_or_default();
    check_key(problems, "key", kind, key);
    if expected_key.is_some_and(|expected| expected != key) {
        problems.add("frontmatter key does not match the file's path");
    }
    if front.get("managed-by") != Some(MANAGED_BY) {
        problems.add("frontmatter managed-by must be 'byte-stack/capture'");
    }
    let trigger = front.get("use-when").map(strip);
    let has_length = |text: &str| (10..=200).contains(&text.chars().count());
    match trigger {
        Some(text) if !has_length(text) => {
            problems.add("frontmatter use-when must be 10..200 chars");
        }
        None if kind == Some(Kind::Playbooks) => {
            problems.add("frontmatter use-when is required for playbooks (10..200 chars)");
        }
        _ => {}
    }
    let in_body = lines(&front.body)
        .into_iter()
        .find_map(|row| row.strip_prefix("Use when: "));
    if in_body.is_some_and(|text| Some(strip(text)) != trigger) {
        problems.add("body 'Use when: ' conflicts with frontmatter use-when");
    }
    if let Some(text) = trigger {
        if text.contains(is_line_break) {
            problems.add("frontmatter use-when must be a single line");
        }
        problems.safety("use-when", text);
    }
}

/// What a write would do to its target.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WriteStatus {
    /// The target does not exist.
    Create,
    /// The target already has the text.
    Unchanged,
    /// The target is a captured file without edits by hand, and gets the new text.
    Update,
    /// The target has other text and stays as it is.
    Conflict,
    /// The target has edits by hand, and `force` replaces them.
    ForceOverwrite,
}

impl WriteStatus {
    /// Returns the word that output uses.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Create => "create",
            Self::Unchanged => "unchanged",
            Self::Update => "update",
            Self::Conflict => "conflict",
            Self::ForceOverwrite => "force-overwrite",
        }
    }

    /// Reports a status that changes the target.
    #[must_use]
    pub const fn writes(self) -> bool {
        matches!(self, Self::Create | Self::Update | Self::ForceOverwrite)
    }

    /// Returns the exit code of a command that stops here: 3 for a conflict.
    #[must_use]
    pub const fn exit_code(self) -> i32 {
        match self {
            Self::Conflict => 3,
            _ => 0,
        }
    }
}

/// A planned write. Making it touches no file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WritePlan {
    /// What the write does.
    pub status: WriteStatus,
    /// Why, in fixed text.
    pub reason: &'static str,
    /// The change as a unified diff. It can hold secrets of the old file, so redact it before you print it.
    pub diff: String,
}

/// Decides what to do with a target, from its current text and the new text.
///
/// `update` allows a captured file without edits by hand to change. `force` allows every change.
#[must_use]
pub fn plan_write(
    existing: Option<&str>,
    rendered: &str,
    target: &str,
    update: bool,
    force: bool,
) -> WritePlan {
    let plan = |status, reason| {
        let from = existing.map_or_else(|| "/dev/null".to_owned(), |_| format!("a/{target}"));
        WritePlan {
            status,
            reason,
            diff: unified_diff(
                existing.unwrap_or(""),
                rendered,
                &from,
                &format!("b/{target}"),
            ),
        }
    };
    let Some(old) = existing else {
        return plan(WriteStatus::Create, "new playbook");
    };
    if old == rendered {
        return plan(WriteStatus::Unchanged, "already up to date");
    }
    let managed =
        parse_frontmatter(old).is_ok_and(|front| front.get("managed-by") == Some(MANAGED_BY));
    match (managed && has_valid_hash(old), managed, force) {
        (true, _, _) if update || force => plan(WriteStatus::Update, "clean managed update"),
        (true, _, _) => plan(
            WriteStatus::Conflict,
            "existing managed playbook differs; pass --update to apply",
        ),
        (false, true, true) => plan(
            WriteStatus::ForceOverwrite,
            "forced overwrite of managed-modified file",
        ),
        (false, false, true) => plan(
            WriteStatus::ForceOverwrite,
            "forced overwrite of manual file",
        ),
        (false, true, false) => plan(
            WriteStatus::Conflict,
            "refusing to overwrite managed-modified file without --force",
        ),
        (false, false, false) => plan(
            WriteStatus::Conflict,
            "refusing to overwrite manual file without --force",
        ),
    }
}

/// How many unchanged lines a diff shows around a change.
const CONTEXT: usize = 3;
/// The largest table for the line comparison. Larger changes show as one block.
const MAX_CELLS: usize = 4_000_000;

/// One run of lines: equal in both texts, or replaced.
struct Block {
    old: Range<usize>,
    new: Range<usize>,
    equal: bool,
}

/// Returns the change between two texts as a unified diff. Equal texts give an empty one.
#[must_use]
pub fn unified_diff(old: &str, new: &str, from: &str, to: &str) -> String {
    if old == new {
        return String::new();
    }
    let (a, b) = (lines_keep_ends(old), lines_keep_ends(new));
    let blocks = compare(&a, &b);
    let mut out = format!("--- {from}\n+++ {to}\n");
    let mut at = 0;
    while let Some(first) = blocks[at..].iter().position(|block| !block.equal) {
        let first = at + first;
        // A short equal run between two changes keeps them in one hunk.
        let mut last = first;
        while let [gap, _, ..] = &blocks[last + 1..]
            && gap.old.len() <= 2 * CONTEXT
        {
            last += 2;
        }
        let before = first
            .checked_sub(1)
            .map_or(0, |gap| blocks[gap].old.len().min(CONTEXT));
        let after = blocks
            .get(last + 1)
            .map_or(0, |gap| gap.old.len().min(CONTEXT));
        let span = |start: usize, end: usize| {
            let (start, len) = (start - before, end + after - (start - before));
            match len {
                0 => format!("{start},0"),
                1 => format!("{}", start + 1),
                _ => format!("{},{len}", start + 1),
            }
        };
        let old_span = span(blocks[first].old.start, blocks[last].old.end);
        let new_span = span(blocks[first].new.start, blocks[last].new.end);
        let _ = writeln!(out, "@@ -{old_span} +{new_span} @@");
        let mut row = |mark: char, text: &str| {
            out.push(mark);
            out.push_str(text);
            if !text.ends_with('\n') {
                out.push_str("\n\\ No newline at end of file\n");
            }
        };
        let start = blocks[first].old.start;
        a[start - before..start]
            .iter()
            .for_each(|text| row(' ', text));
        for block in &blocks[first..=last] {
            if block.equal {
                a[block.old.clone()].iter().for_each(|text| row(' ', text));
            } else {
                a[block.old.clone()].iter().for_each(|text| row('-', text));
                b[block.new.clone()].iter().for_each(|text| row('+', text));
            }
        }
        let end = blocks[last].old.end;
        a[end..end + after].iter().for_each(|text| row(' ', text));
        at = last + 1;
    }
    out
}

/// Splits two texts into equal and replaced runs, which take turns.
fn compare(a: &[&str], b: &[&str]) -> Vec<Block> {
    let head = a.iter().zip(b).take_while(|(x, y)| x == y).count();
    let (a_rest, b_rest) = (&a[head..], &b[head..]);
    let tail = a_rest
        .iter()
        .rev()
        .zip(b_rest.iter().rev())
        .take_while(|(x, y)| x == y)
        .count();
    let (a_mid, b_mid) = (
        &a_rest[..a_rest.len() - tail],
        &b_rest[..b_rest.len() - tail],
    );
    let mut blocks: Vec<Block> = Vec::new();
    let mut push = |old: usize, new: usize, equal: bool| {
        if old + new == 0 {
            return;
        }
        match blocks.last_mut() {
            Some(last) if last.equal == equal => {
                last.old.end += old;
                last.new.end += new;
            }
            last => {
                let (i, j) = last.map_or((0, 0), |last| (last.old.end, last.new.end));
                blocks.push(Block {
                    old: i..i + old,
                    new: j..j + new,
                    equal,
                });
            }
        }
    };
    push(head, head, true);
    let width = b_mid.len() + 1;
    if a_mid.len().saturating_mul(width) > MAX_CELLS {
        push(a_mid.len(), b_mid.len(), false);
    } else {
        // Each cell is the length of the longest common run of lines from there to the end.
        let mut table = vec![0_u32; (a_mid.len() + 1) * width];
        for i in (0..a_mid.len()).rev() {
            for j in (0..b_mid.len()).rev() {
                table[i * width + j] = if a_mid[i] == b_mid[j] {
                    table[(i + 1) * width + j + 1] + 1
                } else {
                    table[(i + 1) * width + j].max(table[i * width + j + 1])
                };
            }
        }
        let (mut i, mut j) = (0, 0);
        while i < a_mid.len() || j < b_mid.len() {
            if i < a_mid.len() && j < b_mid.len() && a_mid[i] == b_mid[j] {
                push(1, 1, true);
                i += 1;
                j += 1;
            } else if j == b_mid.len()
                || (i < a_mid.len() && table[(i + 1) * width + j] >= table[i * width + j + 1])
            {
                push(1, 0, false);
                i += 1;
            } else {
                push(0, 1, false);
                j += 1;
            }
        }
    }
    push(tail, tail, true);
    blocks
}
