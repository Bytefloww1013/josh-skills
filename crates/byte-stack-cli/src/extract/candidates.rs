//! Checks a candidates file: its fields, the rules of each asset kind, and that each citation is true.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

use byte_stack_core::assets::{
    KINDS, Kind, PayloadRules, SCHEMA_VERSION, is_capture_key, parse_markdown, validate_key,
    validate_payload,
};
use byte_stack_core::claims::squash;
use byte_stack_core::fs_safe::{check_regular, checked, read_bounded};
use byte_stack_core::rx;
use byte_stack_core::rx::{is_space, lines, strip, unix_line_ends};
use byte_stack_core::safety::{FixedError, SafeLabel, has_local_path, has_secret};
use serde_json::{Map, Value};

use super::Worktree;
use super::signals::{SignalKind, Signals, citable_lines, is_structured, shortened};
use super::sort::exclusion;
use crate::context::reason;

const CATEGORIES: [&str; 4] = ["workflow", "convention", "rule", "knowledge"];
const CANDIDATE_FIELDS: [&str; 9] = [
    "id",
    "category",
    "kind",
    "key",
    "provenance",
    "rationale",
    "payload",
    "content",
    "executable",
];
const PROVENANCE_FIELDS: [&str; 4] = ["path", "command", "key", "line"];
/// More candidates than this are too many for a person to approve one by one.
const MAX_CANDIDATES: usize = 50;
const MAX_CITATIONS: usize = 20;
/// The longest content of a reference or a script, in bytes.
pub(super) const MAX_CONTENT: usize = 64 * 1024;
/// How much of a cited or steering file is read, in bytes.
pub(super) const MAX_CITED: u64 = 1024 * 1024;

rx! {
    SCRIPT_KEY =
        r"\A[a-z0-9]+(?:[-_][a-z0-9]+)*(?:/[a-z0-9]+(?:[-_][a-z0-9]+)*)*(?:\.[a-z0-9]+)?\z"
}

/// What a candidate puts in its file.
#[derive(Clone, Debug)]
pub(super) enum Body {
    /// The payload of a playbook or workflow, as `capture-playbook` takes it.
    Payload(Value),
    /// The text of a reference or script, with `\n` line ends and one at its end.
    Content { text: String, is_executable: bool },
}

/// A candidate that passed every check.
#[derive(Clone, Debug)]
pub(super) struct Candidate {
    pub(super) id: String,
    pub(super) category: String,
    pub(super) kind: Kind,
    pub(super) key: String,
    pub(super) provenance: Value,
    pub(super) title: String,
    pub(super) trigger: String,
    pub(super) body: Body,
}

impl Candidate {
    /// Returns the files that the candidate cites.
    pub(super) fn cited(&self) -> impl Iterator<Item = &str> {
        let items = self.provenance.as_array().into_iter().flatten();
        items.filter_map(|item| item.get("path")?.as_str())
    }
}

/// Names a value in a message only when it is a plain label.
pub(super) fn label(text: &str) -> String {
    SafeLabel::new(text).map_or_else(
        || "(name not shown)".to_owned(),
        |label| label.as_str().to_owned(),
    )
}

/// Collects what is wrong. A message never repeats a value that is no plain label.
#[derive(Debug, Default)]
struct Problems(Vec<String>);

impl Problems {
    fn add(&mut self, place: &str, message: impl fmt::Display) {
        self.0.push(format!("{place}{message}"));
    }

    fn unknown(&mut self, map: &Map<String, Value>, allowed: &[&str], intro: &str) -> bool {
        let names: BTreeSet<String> = map
            .keys()
            .filter(|name| !allowed.contains(&name.as_str()))
            .map(|name| label(name))
            .collect();
        if names.is_empty() {
            return false;
        }
        let names: Vec<String> = names.into_iter().collect();
        self.0.push(format!("{intro} {}", names.join(", ")));
        true
    }

    /// Refuses a home path and a secret. A tracked path can hold a folder named `home`.
    fn unsafe_text(&mut self, place: &str, text: &str, is_tracked_path: bool) {
        if has_local_path(text, is_tracked_path) {
            self.add(place, " must not contain a machine-local home path");
        }
        if has_secret(text) {
            self.add(place, " appears to contain a secret or credential");
        }
    }
}

/// Returns a string that holds more than white space, up to a number of characters.
fn filled(value: &Value, max: usize) -> Option<&str> {
    let text = value.as_str()?;
    (!strip(text).is_empty() && text.chars().count() <= max).then_some(text)
}

/// What a citation of one file is checked against.
struct Cited {
    line_count: usize,
    commands: Vec<(usize, String)>,
    /// The keys, for a file that has a structure.
    keys: Option<Vec<(usize, String)>>,
}

impl Cited {
    fn read(worktree: &Worktree<'_>, path: &str) -> Result<Self, FixedError> {
        let parts: Vec<&str> = path.split('/').collect();
        let target = checked(&worktree.repo, &parts).map_err(|error| reason(&error))?;
        check_regular(&target).map_err(|error| reason(&error))?;
        if !target.exists() {
            return Err(FixedError::new("missing file in worktree"));
        }
        let (raw, _) = read_bounded(&target, MAX_CITED).map_err(|error| reason(&error))?;
        let text = String::from_utf8_lossy(&raw);
        let line_count = lines(&text).len();
        if !is_structured(path) {
            return Ok(Self {
                line_count,
                commands: citable_lines(path, &text),
                keys: None,
            });
        }
        let (mut commands, mut keys) = (Vec::new(), Vec::new());
        for signal in Signals::for_provenance(path, &text).found {
            let place = match signal.kind {
                SignalKind::Command => &mut commands,
                _ => &mut keys,
            };
            // A citation can also hold the short form that an inventory prints.
            place.extend(shortened(&signal.text).map(|text| (signal.line, text)));
            place.push((signal.line, signal.text));
            keys.extend(signal.key.map(|key| (signal.line, key)));
        }
        Ok(Self {
            line_count,
            commands,
            keys: Some(keys),
        })
    }

    fn has_command(&self, command: &str, line: Option<usize>) -> bool {
        let command = squash(command);
        self.commands
            .iter()
            .filter(|(at, _)| line.is_none_or(|line| line == *at))
            .any(|(_, text)| {
                if self.keys.is_some() {
                    *text == command
                } else {
                    holds_words(&squash(text), &command)
                }
            })
    }
}

/// Reports a text that holds the words between spaces, quotes or its ends.
fn holds_words(text: &str, words: &str) -> bool {
    let is_edge = |ch: char| is_space(ch) || matches!(ch, '\'' | '"' | '`');
    let mut from = 0;
    while let Some(found) = text[from..].find(words) {
        let start = from + found;
        let end = start + words.len();
        if text[..start].chars().next_back().is_none_or(is_edge)
            && text[end..].chars().next().is_none_or(is_edge)
        {
            return true;
        }
        from = start + words.chars().next().map_or(1, char::len_utf8);
    }
    false
}

/// Checks the candidates of one file.
struct Checker<'a> {
    worktree: &'a Worktree<'a>,
    modes: BTreeMap<&'a str, &'a str>,
    cited: BTreeMap<String, Result<Cited, FixedError>>,
    ids: BTreeSet<String>,
    problems: Problems,
}

/// Checks a whole candidates file, and returns its candidates or everything that is wrong with it.
pub(super) fn check(worktree: &Worktree<'_>, data: &Value) -> Result<Vec<Candidate>, Vec<String>> {
    let Some(envelope) = data.as_object() else {
        return Err(vec!["candidates input must be a JSON object".to_owned()]);
    };
    let mut checker = Checker {
        worktree,
        modes: worktree
            .tracked
            .iter()
            .map(|file| (file.path.as_str(), file.mode.as_str()))
            .collect(),
        cited: BTreeMap::new(),
        ids: BTreeSet::new(),
        problems: Problems::default(),
    };
    let problems = &mut checker.problems;
    let fields = ["schema_version", "candidates"];
    problems.unknown(envelope, &fields, "unknown envelope field(s):");
    match envelope.get("schema_version") {
        None => problems.add("", "missing required field: schema_version"),
        Some(version) if version.as_i64() != Some(SCHEMA_VERSION) => {
            problems.add("schema_version must be integer ", SCHEMA_VERSION);
        }
        Some(_) => {}
    }
    let mut found = Vec::new();
    match envelope.get("candidates").map(Value::as_array) {
        None => problems.add("", "missing required field: candidates"),
        Some(None) => problems.add("", "candidates must be an array"),
        Some(Some(items)) => {
            if items.len() > MAX_CANDIDATES {
                problems.add("candidates must contain at most 50 items", "");
            }
            for (at, item) in items.iter().enumerate() {
                found.extend(checker.candidate(&format!("candidates[{at}]"), item));
            }
        }
    }
    if checker.problems.0.is_empty() {
        Ok(found)
    } else {
        Err(checker.problems.0)
    }
}

impl Checker<'_> {
    /// Checks one candidate. It returns `None` only after it reported a problem.
    fn candidate(&mut self, place: &str, item: &Value) -> Option<Candidate> {
        let Some(fields) = item.as_object() else {
            self.problems.add(place, " must be an object");
            return None;
        };
        let intro = format!("{place} has unknown field(s):");
        self.problems.unknown(fields, &CANDIDATE_FIELDS, &intro);
        for name in ["id", "category", "kind", "key", "provenance"] {
            if !fields.contains_key(name) {
                self.problems
                    .add(place, format_args!(" missing required field: {name}"));
            }
        }
        let category = self.one_of(place, fields, "category", &CATEGORIES);
        let kinds = KINDS.map(Kind::as_str);
        let kind = self
            .one_of(place, fields, "kind", &kinds)
            .and_then(Kind::parse);
        let key = fields.get("key").and_then(|key| self.key(place, key, kind));
        self.id(place, fields, kind, key);
        self.rationale(place, fields);
        if let Some(executable) = fields.get("executable") {
            if !executable.is_boolean() {
                self.problems.add(place, ".executable must be a boolean");
            } else if kind.is_some_and(|kind| kind != Kind::Scripts) {
                let message = ".executable is only allowed when kind is 'scripts'";
                self.problems.add(place, message);
            }
        }
        if let Some(provenance) = fields.get("provenance") {
            self.provenance(place, provenance);
        }
        let kind = kind?;
        let (title, trigger, body) = if kind.is_markdown_only() {
            self.payload(place, fields, kind, key)?
        } else {
            self.content(place, fields, kind)?
        };
        Some(Candidate {
            id: fields.get("id")?.as_str()?.to_owned(),
            category: category?.to_owned(),
            kind,
            key: key?.to_owned(),
            provenance: fields.get("provenance")?.clone(),
            title,
            trigger,
            body,
        })
    }

    fn one_of<'v>(
        &mut self,
        place: &str,
        fields: &'v Map<String, Value>,
        name: &str,
        allowed: &[&str],
    ) -> Option<&'v str> {
        let value = fields.get(name)?.as_str();
        let known = value.filter(|value| allowed.contains(value));
        if known.is_none() {
            let allowed = allowed.join(", ");
            self.problems
                .add(place, format_args!(".{name} must be one of: {allowed}"));
        }
        known
    }

    /// Checks a key, and returns every string, so that later checks can compare it.
    fn key<'v>(&mut self, place: &str, key: &'v Value, kind: Option<Kind>) -> Option<&'v str> {
        let place = format!("{place}.key");
        let Some(key) = key.as_str() else {
            self.problems.add(&place, " must be a string");
            return None;
        };
        self.problems.unsafe_text(&place, key, false);
        let kind = kind?;
        if let Err(error) = validate_key(kind, key) {
            self.problems.add(&place, format_args!(": {error}"));
        }
        if kind == Kind::Scripts {
            if !(2..=120).contains(&key.chars().count()) || !SCRIPT_KEY.is_match(key, false) {
                let message = " must be lowercase path (2..120 chars, alphanumeric/-/_ with optional extension)";
                self.problems.add(&place, message);
            }
        } else if !is_capture_key(key) {
            let message = " must be lowercase kebab-case path ending in .md (4..120 chars)";
            self.problems.add(&place, message);
        }
        Some(key)
    }

    fn id(
        &mut self,
        place: &str,
        fields: &Map<String, Value>,
        kind: Option<Kind>,
        key: Option<&str>,
    ) {
        let Some(id) = fields.get("id") else {
            return;
        };
        let Some(id) = filled(id, usize::MAX) else {
            self.problems.add(place, ".id must be a non-empty string");
            return;
        };
        if let (Some(kind), Some(key)) = (kind, key)
            && id.split_once('/') != Some((kind.as_str(), key))
        {
            let expected = label(&format!("{}/{key}", kind.as_str()));
            self.problems
                .add(place, format_args!(".id must equal '{expected}'"));
        }
        if !self.ids.insert(id.to_owned()) {
            self.problems.add("duplicate candidate id: ", label(id));
        }
    }

    fn rationale(&mut self, place: &str, fields: &Map<String, Value>) {
        let Some(rationale) = fields.get("rationale") else {
            return;
        };
        let place = format!("{place}.rationale");
        let text = rationale
            .as_str()
            .filter(|text| (3..=400).contains(&strip(text).chars().count()));
        match text {
            Some(text) => self.problems.unsafe_text(&place, text, false),
            None => self
                .problems
                .add(&place, " must be a string (3..400 chars)"),
        }
    }

    fn provenance(&mut self, place: &str, provenance: &Value) {
        let citations = provenance
            .as_array()
            .filter(|items| (1..=MAX_CITATIONS).contains(&items.len()));
        let Some(citations) = citations else {
            let message = ".provenance must be a non-empty array (1..20 items)";
            self.problems.add(place, message);
            return;
        };
        for (at, citation) in citations.iter().enumerate() {
            let place = format!("{place}.provenance[{at}]");
            let Some(citation) = citation.as_object() else {
                self.problems.add(&place, " must be an object");
                continue;
            };
            let intro = format!("{place} has unknown field(s):");
            self.problems.unknown(citation, &PROVENANCE_FIELDS, &intro);
            if let Some(path) = self.cited_path(&place, citation) {
                self.citation(&place, citation, path);
            }
        }
    }

    /// Checks the path of a citation, and reads its file when it is the first one of that file.
    fn cited_path<'v>(&mut self, place: &str, citation: &'v Map<String, Value>) -> Option<&'v str> {
        let place = format!("{place}.path");
        let Some(path) = citation
            .get("path")
            .and_then(|path| filled(path, usize::MAX))
        else {
            self.problems.add(&place, " must be a non-empty string");
            return None;
        };
        self.problems.unsafe_text(&place, path, true);
        if path.starts_with('/') || path.contains('\\') || path.split('/').any(|part| part == "..")
        {
            self.problems
                .add(&place, " must be a repo-relative POSIX path");
            return None;
        }
        let Some(mode) = self.modes.get(path) else {
            let path = label(path);
            self.problems.add(
                &place,
                format_args!(" is not a tracked repository file: {path}"),
            );
            return None;
        };
        if let Some(excluded) = exclusion(path, mode) {
            let path = label(path);
            self.problems
                .add(&place, format_args!(" is excluded ({excluded}): {path}"));
            return None;
        }
        if !self.cited.contains_key(path) {
            let cited = Cited::read(self.worktree, path);
            self.cited.insert(path.to_owned(), cited);
        }
        Some(path)
    }

    /// Checks the line, the command and the key of a citation against its file.
    fn citation(&mut self, place: &str, citation: &Map<String, Value>, path: &str) {
        let problems = &mut self.problems;
        let cited = match self.cited.get(path) {
            Some(Ok(cited)) => cited,
            Some(Err(error)) => {
                problems.add(place, format_args!(".path unreadable or unsafe: {error}"));
                return;
            }
            None => return,
        };
        let path = label(path);
        let mut line = None;
        if let Some(given) = citation.get("line") {
            let given = given.as_u64().filter(|&line| line > 0);
            line = given
                .and_then(|line| usize::try_from(line).ok())
                .filter(|&line| line <= cited.line_count);
            match given {
                None => problems.add(place, ".line must be a positive integer"),
                Some(given) if line.is_none() => {
                    let count = cited.line_count;
                    problems.add(
                        place,
                        format_args!(".line {given} exceeds {path} length ({count} lines)"),
                    );
                }
                Some(_) => {}
            }
        }
        // A wrong line is reported already, and nothing can match it.
        let can_match = line.is_some() || !citation.contains_key("line");
        let at = line.map_or_else(String::new, |line| format!(" at line {line}"));

        if let Some(command) = citation.get("command") {
            let place = format!("{place}.command");
            if let Some(command) = filled(command, 400) {
                problems.unsafe_text(&place, command, false);
                if can_match && !cited.has_command(command, line) {
                    problems.add(&place, format_args!(" not found{at} in {path}; cite the command text as printed by inventory, or cite path plus line"));
                }
            } else {
                problems.add(&place, " must be a non-empty string (<= 400 chars)");
            }
        }
        if let Some(key) = citation.get("key") {
            let place = format!("{place}.key");
            let Some(key) = filled(key, 200) else {
                problems.add(&place, " must be a non-empty string (<= 200 chars)");
                return;
            };
            problems.unsafe_text(&place, key, false);
            let Some(keys) = &cited.keys else {
                problems.add(
                    &place,
                    format_args!(" is not supported for {path}; cite path and line instead"),
                );
                return;
            };
            let key = squash(key);
            let is_found = keys
                .iter()
                .any(|(at, known)| *known == key && line.is_none_or(|line| line == *at));
            if can_match && !is_found {
                problems.add(&place, format_args!(" not found{at} in {path}; cite the key text as printed by inventory, or cite path plus line"));
            }
        }
    }

    /// Reports a body in the wrong field, and returns the one in the right field.
    fn body<'v>(
        &mut self,
        place: &str,
        fields: &'v Map<String, Value>,
        kind: Kind,
        (right, wrong): (&str, &str),
    ) -> Option<&'v Value> {
        let kind = kind.as_str();
        if fields.contains_key(wrong) {
            self.problems.add(
                place,
                format_args!(".{wrong} is not allowed for {kind}; use {right}"),
            );
        }
        let body = fields.get(right);
        if body.is_none() {
            self.problems
                .add(place, format_args!(".{right} is required for {kind}"));
        }
        body
    }

    fn payload(
        &mut self,
        place: &str,
        fields: &Map<String, Value>,
        kind: Kind,
        key: Option<&str>,
    ) -> Option<(String, String, Body)> {
        let payload = self.body(place, fields, kind, ("payload", "content"))?;
        let place = format!("{place}.payload");
        let Some(payload) = payload.as_object() else {
            self.problems.add(&place, " must be an object");
            return None;
        };
        // The candidate names the kind and key itself.
        let own = ["schema_version", "kind", "key"];
        let allowed = PayloadRules::new().allowed;
        let allowed: Vec<&str> = allowed
            .into_iter()
            .filter(|name| !own.contains(name))
            .collect();
        let intro = format!("{place} has unknown field(s):");
        if self.problems.unknown(payload, &allowed, &intro) {
            return None;
        }
        let mut full = Map::new();
        full.insert("schema_version".into(), SCHEMA_VERSION.into());
        full.insert("kind".into(), kind.as_str().into());
        full.insert("key".into(), key.unwrap_or("placeholder.md").into());
        full.extend(payload.clone());
        let full = Value::Object(full);
        for problem in validate_payload(&full) {
            self.problems.add(&place, format_args!(": {problem}"));
        }
        let text = |name: &str| {
            let text = payload.get(name).and_then(Value::as_str);
            text.unwrap_or_default().to_owned()
        };
        Some((text("title"), text("use_when"), Body::Payload(full)))
    }

    fn content(
        &mut self,
        place: &str,
        fields: &Map<String, Value>,
        kind: Kind,
    ) -> Option<(String, String, Body)> {
        let content = self.body(place, fields, kind, ("content", "payload"))?;
        let place = format!("{place}.content");
        let Some(content) = filled(content, usize::MAX) else {
            self.problems.add(&place, " must be a non-empty string");
            return None;
        };
        let mut text = unix_line_ends(content.to_owned());
        if !text.ends_with('\n') {
            text.push('\n');
        }
        if text.len() > MAX_CONTENT {
            self.problems
                .add(&place, format_args!(" exceeds {MAX_CONTENT} bytes"));
        }
        self.problems.unsafe_text(&place, &text, false);
        let (mut title, mut trigger) = (String::new(), String::new());
        if kind == Kind::References {
            match parse_markdown(&text) {
                Ok(summary) => (title, trigger) = (summary.title, summary.trigger),
                Err(error) => self
                    .problems
                    .add(&place, format_args!(" invalid reference: {error}")),
            }
        }
        let is_executable = fields.get("executable") == Some(&Value::Bool(true));
        let body = Body::Content {
            text,
            is_executable,
        };
        Some((title, trigger, body))
    }
}
