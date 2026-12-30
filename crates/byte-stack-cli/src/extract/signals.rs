//! Finds the commands, keys and headings of a file, each with its line.

use byte_stack_core::rx;
use byte_stack_core::rx::{is_space, lines, strip};
use byte_stack_core::safety::Sanitizer;
use serde_json::{Map, Value, json};

use super::sort::suffix;

/// The most signals that an inventory shows of one file.
pub(super) const MAX_SIGNALS: usize = 30;
/// The longest text of a signal in an inventory, in characters.
const MAX_TEXT: usize = 200;

/// Settings files with sections whose names carry no usual suffix.
const INI_NAMES: [&str; 6] = [
    ".editorconfig",
    ".flake8",
    ".pylintrc",
    "pylintrc",
    ".bandit",
    ".shellcheckrc",
];
const MAKE_NAMES: [&str; 3] = ["makefile", "gnumakefile", "justfile"];

rx! { MARKDOWN_HEADING = r"^#{1,4}\s+\S" }
rx! { JSON_KEY = r#"^\s{1,2}"([^"]+)"\s*:"# }
rx! { YAML_RUN = r"^(\s*)(?:-\s*)?run:\s*(.*)$" }
rx! { YAML_BLOCK = r"^[|>][+-]?[0-9]*(?:\s+#.*)?$" }
rx! { YAML_NAMED = r"^\s*(?:-\s*)?((?:uses|repo|id):\s*.+)$" }
rx! { YAML_TOP = r"^([A-Za-z0-9_.-]+):" }
rx! { MAKE_TARGET = r"^([A-Za-z0-9_./-]+)\s*:(?!=)" }
rx! { INI_SECTION = r"^\[{1,2}([^\]]+)\]{1,2}\s*(?:[#;].*)?$" }
rx! { FUNCTION = r"^(?:def|async def|function|export function)\s+[A-Za-z0-9_-]+" }
rx! { TOOL_CALL = r"^(?:python3?|node|npm|pnpm|yarn|pytest|go|cargo|git|make|bash|sh|rg)\s+\S" }

/// What a signal is.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum SignalKind {
    Command,
    Key,
    Heading,
    Summary,
}

impl SignalKind {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Command => "command",
            Self::Key => "key",
            Self::Heading => "heading",
            Self::Summary => "summary",
        }
    }
}

/// One line of a file that says what the file does.
#[derive(Clone, Debug)]
pub(super) struct Signal {
    pub(super) kind: SignalKind,
    pub(super) line: usize,
    pub(super) text: String,
    /// The name of a command, such as `scripts.test`.
    pub(super) key: Option<String>,
}

impl Signal {
    pub(super) fn to_json(&self) -> Value {
        let mut out = Map::new();
        out.insert("kind".into(), self.kind.as_str().into());
        out.insert("line".into(), json!(self.line));
        out.insert("text".into(), self.text.as_str().into());
        if let Some(key) = &self.key {
            out.insert("key".into(), key.as_str().into());
        }
        Value::Object(out)
    }
}

/// The signals of one file. With a sanitizer they are the ones that an inventory prints: short, and without the
/// sensitive ones.
#[derive(Debug, Default)]
pub(super) struct Signals<'a> {
    sanitizer: Option<&'a Sanitizer>,
    pub(super) found: Vec<Signal>,
    /// Whether a text was shortened or a signal left out for its number.
    pub(super) is_cut: bool,
    /// How many signals were left out because they hold a secret or a local path.
    pub(super) withheld: usize,
}

/// Puts one space in the place of each run of white space.
pub(super) fn collapse(text: &str) -> String {
    let words: Vec<&str> = text
        .split(is_space)
        .filter(|word| !word.is_empty())
        .collect();
    words.join(" ")
}

/// Returns the form that an inventory prints for a long text, or `None` for a text that it prints whole.
pub(super) fn shortened(text: &str) -> Option<String> {
    (text.chars().count() > MAX_TEXT)
        .then(|| text.chars().take(MAX_TEXT - 3).collect::<String>() + "...")
}

impl<'a> Signals<'a> {
    /// Reads what an inventory shows. A script shows only its summary.
    pub(super) fn for_inventory(
        path: &str,
        text: &str,
        is_script: bool,
        sanitizer: &'a Sanitizer,
    ) -> Self {
        let mut signals = Self {
            sanitizer: Some(sanitizer),
            ..Self::default()
        };
        if is_script {
            if let Some((line, summary)) = script_summary(&lines(text)) {
                signals.add(SignalKind::Summary, line, summary);
            }
        } else {
            signals.read(path, text);
        }
        signals
    }

    /// Reads every signal in full, to check a citation against.
    pub(super) fn for_provenance(path: &str, text: &str) -> Self {
        let mut signals = Self::default();
        signals.read(path, text);
        signals
    }

    fn add(&mut self, kind: SignalKind, line: usize, text: &str) {
        self.add_named(kind, line, text, None);
    }

    fn add_named(&mut self, kind: SignalKind, line: usize, text: &str, key: Option<&str>) {
        if let Some(sanitizer) = self.sanitizer
            && (sanitizer.is_sensitive(text) || key.is_some_and(|key| sanitizer.is_sensitive(key)))
        {
            self.withheld += 1;
            return;
        }
        let mut text = collapse(text);
        if text.is_empty() {
            return;
        }
        if self.sanitizer.is_some() {
            if let Some(short) = shortened(&text) {
                text = short;
                self.is_cut = true;
            }
            if self.found.len() >= MAX_SIGNALS {
                self.is_cut = true;
                return;
            }
        }
        self.found.push(Signal {
            kind,
            line,
            text,
            key: key.map(str::to_owned),
        });
    }

    fn read(&mut self, path: &str, text: &str) {
        let name = file_name(path);
        let lines = lines(text);
        match suffix(&name) {
            "md" | "mdx" => self.read_markdown(&lines),
            "json" | "jsonc" => self.read_json(&name, text, &lines),
            "yml" | "yaml" => self.read_yaml(&lines),
            "mk" => self.read_make(&lines, false),
            "toml" | "ini" | "cfg" => self.read_ini(&lines),
            _ if MAKE_NAMES.contains(&name.as_str()) => self.read_make(&lines, name == "justfile"),
            _ if INI_NAMES.contains(&name.as_str()) => self.read_ini(&lines),
            _ => self.read_plain(&lines),
        }
    }

    fn read_markdown(&mut self, lines: &[&str]) {
        for MarkdownLine { at, kind, text } in markdown_lines(lines) {
            match kind {
                MarkdownKind::Heading => self.add(SignalKind::Heading, at, &text),
                MarkdownKind::Command => {
                    let command = text.strip_prefix("$ ").unwrap_or(&text);
                    self.add(SignalKind::Command, at, command);
                }
                MarkdownKind::Other => {}
            }
        }
    }

    fn read_json(&mut self, name: &str, text: &str, lines: &[&str]) {
        let is_package = name == "package.json";
        let Some(properties) = json_properties(text) else {
            for (at, line) in numbered(lines) {
                if let Some(key) = first_group(&JSON_KEY, line)
                    && !(is_package && key == "scripts")
                {
                    self.add(SignalKind::Key, at, key);
                }
            }
            return;
        };
        for property in properties {
            let Property {
                key,
                line,
                value,
                parent,
            } = &property;
            match value {
                Value::String(command) if is_package && parent == "scripts" => {
                    self.add_named(SignalKind::Command, *line, command, Some(key));
                }
                _ if is_package && (!parent.is_empty() || key == "scripts") => {}
                _ => self.add(SignalKind::Key, *line, key),
            }
        }
    }

    fn read_yaml(&mut self, lines: &[&str]) {
        /// The commands of a `run: |` block. A backslash at a line's end joins the next line.
        #[derive(Default)]
        struct Block {
            indent: usize,
            start: usize,
            parts: Vec<String>,
        }
        impl Block {
            fn flush(&mut self, signals: &mut Signals<'_>) {
                let parts: Vec<String> = std::mem::take(&mut self.parts);
                let parts: Vec<&str> = parts
                    .iter()
                    .map(String::as_str)
                    .filter(|part| !part.is_empty())
                    .collect();
                signals.add(SignalKind::Command, self.start, &parts.join(" "));
            }
        }
        let mut block: Option<Block> = None;
        for (at, line) in numbered(lines) {
            let stripped = strip(line);
            if stripped.is_empty() || stripped.starts_with('#') {
                continue;
            }
            let indent = line.len() - line.trim_start_matches(' ').len();
            if let Some(open) = &mut block {
                if indent > open.indent {
                    if open.parts.is_empty() {
                        open.start = at;
                    }
                    if let Some(part) = stripped.strip_suffix('\\') {
                        open.parts.push(part.trim_end_matches(is_space).to_owned());
                    } else {
                        open.parts.push(stripped.to_owned());
                        open.flush(self);
                    }
                    continue;
                }
                open.flush(self);
                block = None;
            }
            if let Some(groups) = YAML_RUN.groups(line) {
                let value = strip(groups[2].unwrap_or_default());
                if YAML_BLOCK.is_match(value, false) {
                    block = Some(Block {
                        indent,
                        ..Block::default()
                    });
                } else {
                    self.add(SignalKind::Command, at, unquoted(value));
                }
            } else if let Some(named) = first_group(&YAML_NAMED, line) {
                self.add(SignalKind::Key, at, named);
            } else if indent == 0
                && let Some(key) = first_group(&YAML_TOP, line)
            {
                self.add(SignalKind::Key, at, key);
            }
        }
        if let Some(mut open) = block {
            open.flush(self);
        }
    }

    fn read_make(&mut self, lines: &[&str], is_just: bool) {
        for (at, line) in logical_lines(lines) {
            if line.starts_with('\t') || (is_just && line.starts_with(' ')) {
                let command = strip(&line);
                if !command.starts_with('#') {
                    let command = command.trim_start_matches(['@', '-', '+']);
                    self.add(SignalKind::Command, at, command);
                }
            } else if let Some(target) = first_group(&MAKE_TARGET, &line)
                && !target.starts_with('.')
            {
                self.add(SignalKind::Key, at, target);
            }
        }
    }

    fn read_ini(&mut self, lines: &[&str]) {
        let mut section = "";
        for (at, line) in numbered(lines) {
            let stripped = strip(line);
            if stripped.is_empty() || stripped.starts_with(['#', ';']) {
                continue;
            }
            if let Some(name) = first_group(&INI_SECTION, stripped) {
                section = strip(name);
                self.add(SignalKind::Key, at, section);
                continue;
            }
            let Some((name, value)) = stripped.split_once('=') else {
                continue;
            };
            let name = strip(name);
            let key = if section.is_empty() {
                name.to_owned()
            } else {
                format!("{section}.{name}")
            };
            if section.ends_with("scripts") {
                let command = unquoted(strip(value));
                self.add_named(SignalKind::Command, at, command, Some(&key));
            } else if !line.starts_with([' ', '\t']) && !name.contains(' ') {
                self.add(SignalKind::Key, at, &key);
            }
        }
    }

    fn read_plain(&mut self, lines: &[&str]) {
        for (at, line) in numbered(lines) {
            let line = strip(line);
            if at == 1 && line.starts_with("#!") {
                self.add(SignalKind::Heading, at, line);
            } else if FUNCTION.is_match(line, false) {
                let head = line.split('{').next().unwrap_or_default();
                self.add(SignalKind::Heading, at, head.trim_end_matches(':'));
            } else if TOOL_CALL.is_match(line, false) {
                self.add(SignalKind::Command, at, line);
            }
        }
    }
}

/// Returns the last part of a path in lower case.
pub(super) fn file_name(path: &str) -> String {
    path.rsplit('/').next().unwrap_or_default().to_lowercase()
}

/// Reports a file whose commands and keys have a structure to check a citation against.
pub(super) fn is_structured(path: &str) -> bool {
    let name = file_name(path);
    matches!(
        suffix(&name),
        "json" | "jsonc" | "yml" | "yaml" | "mk" | "toml" | "ini" | "cfg"
    ) || MAKE_NAMES.contains(&name.as_str())
        || INI_NAMES.contains(&name.as_str())
}

fn numbered<'t>(lines: &[&'t str]) -> impl Iterator<Item = (usize, &'t str)> {
    (1..).zip(lines.iter().copied())
}

fn first_group<'t>(rx: &rx::Rx, text: &'t str) -> Option<&'t str> {
    rx.groups(text)?[1]
}

/// Takes one pair of quotes off.
fn unquoted(text: &str) -> &str {
    ['"', '\'']
        .into_iter()
        .find_map(|quote| text.strip_prefix(quote)?.strip_suffix(quote))
        .unwrap_or(text)
}

/// Returns the first line of the comment or docstring that a script starts with.
fn script_summary<'t>(lines: &[&'t str]) -> Option<(usize, &'t str)> {
    const BLOCKS: [(&str, &str); 3] = [("\"\"\"", "\"\"\""), ("'''", "'''"), ("/*", "*/")];
    let mut open: Option<&str> = None;
    for (at, line) in numbered(lines) {
        let line = strip(line);
        if line.is_empty() || (at == 1 && line.starts_with("#!")) {
            continue;
        }
        let block = match open {
            Some(end) => Some((line, end)),
            None => BLOCKS
                .iter()
                .find_map(|&(start, end)| Some((line.strip_prefix(start)?, end))),
        };
        let body = if let Some((text, end)) = block {
            let closed = text.split_once(end).map(|(body, _)| body);
            open = closed.is_none().then_some(end);
            let body = closed.unwrap_or(text);
            if closed.is_some() || end == "*/" {
                strip(body.trim_start_matches(['*', ' ']))
            } else {
                strip(body)
            }
        } else if line.starts_with('#') || line.starts_with("//") {
            let body = strip(line.trim_start_matches(['#', '/']));
            if body.trim_start_matches(['-', '=', '*']).is_empty() {
                // A line of dashes only draws a box.
                continue;
            }
            body
        } else {
            return None;
        };
        if !body.is_empty() {
            return Some((at, body));
        }
    }
    None
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum MarkdownKind {
    Heading,
    Command,
    Other,
}

/// A stripped line of a Markdown file, or a command that goes over several lines.
#[derive(Debug)]
struct MarkdownLine {
    at: usize,
    kind: MarkdownKind,
    text: String,
}

/// Reads the lines of a Markdown file.
///
/// A command is a line of a shell fence. It alone joins a backslash continuation, and only inside its fence: a
/// comment never continues, and the closing fence is never joined.
fn markdown_lines(lines: &[&str]) -> Vec<MarkdownLine> {
    let mut out = Vec::new();
    // `Some(true)` is a shell fence.
    let mut fence: Option<bool> = None;
    let mut rest = numbered(lines).peekable();
    while let Some((at, line)) = rest.next() {
        let stripped = strip(line);
        let mut text = stripped.to_owned();
        let mut kind = MarkdownKind::Other;
        if let Some(info) = stripped.strip_prefix("```") {
            fence = if fence.is_some() {
                None
            } else {
                let info = info.to_lowercase();
                let language = info.split(is_space).find(|word| !word.is_empty());
                Some(matches!(
                    language,
                    None | Some("sh" | "bash" | "shell" | "zsh" | "console")
                ))
            };
        } else if fence.is_none() && MARKDOWN_HEADING.is_match(stripped, false) {
            kind = MarkdownKind::Heading;
        } else if fence == Some(true) && !stripped.is_empty() && !stripped.starts_with('#') {
            kind = MarkdownKind::Command;
            while continues(&text)
                && let Some((_, next)) = rest.next_if(|(_, next)| !strip(next).starts_with("```"))
            {
                text.pop();
                text.push(' ');
                text.push_str(strip(next));
            }
        }
        out.push(MarkdownLine { at, kind, text });
    }
    out
}

/// Reports a line that ends in a backslash with none, or an even number of them, before it.
fn continues(line: &str) -> bool {
    let body = line.trim_end_matches(is_space);
    (body.len() - body.trim_end_matches('\\').len()) % 2 == 1
}

/// Joins each line that ends in a backslash with the next one.
fn logical_lines(lines: &[&str]) -> Vec<(usize, String)> {
    let mut out = Vec::new();
    let mut rest = numbered(lines).peekable();
    while let Some((at, line)) = rest.next() {
        let mut text = String::new();
        let mut line = line;
        while continues(line)
            && let Some((_, next)) = rest.next()
        {
            let body = line.trim_end_matches(is_space);
            text.push_str(&body[..body.len() - 1]);
            text.push(' ');
            line = next;
        }
        text.push_str(line);
        out.push((at, text));
    }
    out
}

/// The lines of a file that a citation without a structure is checked against.
pub(super) fn citable_lines(path: &str, text: &str) -> Vec<(usize, String)> {
    let lines = lines(text);
    if matches!(suffix(&file_name(path)), "md" | "mdx") {
        return markdown_lines(&lines)
            .into_iter()
            .map(|line| (line.at, line.text))
            .collect();
    }
    logical_lines(&lines)
}

/// One property of a JSON object.
#[derive(Debug)]
struct Property {
    /// The names on the way to the property, joined with dots.
    key: String,
    line: usize,
    value: Value,
    parent: String,
}

/// Lists the properties of a JSON object and of the three levels below it, or returns `None` for bad JSON.
fn json_properties(text: &str) -> Option<Vec<Property>> {
    let mut walk = JsonWalk {
        text,
        counted: 0,
        line: 1,
        found: Vec::new(),
    };
    let start = walk.after_space(0);
    if walk.at(start) == Some(b'{') {
        walk.object(start, "", 0)?;
    }
    Some(walk.found)
}

struct JsonWalk<'t> {
    text: &'t str,
    /// The place up to which `line` counts the lines. The walk only goes forward.
    counted: usize,
    line: usize,
    found: Vec<Property>,
}

impl JsonWalk<'_> {
    fn at(&self, place: usize) -> Option<u8> {
        self.text.as_bytes().get(place).copied()
    }

    fn after_space(&self, place: usize) -> usize {
        let rest = &self.text[place..];
        place + rest.len() - rest.trim_start_matches([' ', '\t', '\r', '\n']).len()
    }

    /// Reads one value, and returns it with the place after it.
    fn value(&self, place: usize) -> Option<(Value, usize)> {
        let mut values = serde_json::Deserializer::from_str(&self.text[place..]).into_iter();
        let value = values.next()?.ok()?;
        Some((value, place + values.byte_offset()))
    }

    fn line_of(&mut self, place: usize) -> usize {
        self.line += self.text[self.counted..place].matches('\n').count();
        self.counted = place;
        self.line
    }

    fn object(&mut self, open: usize, parent: &str, depth: usize) -> Option<()> {
        let mut place = self.after_space(open + 1);
        if self.at(place) == Some(b'}') {
            return Some(());
        }
        loop {
            let (Value::String(name), end) = self.value(place)? else {
                return None;
            };
            let line = self.line_of(place);
            let colon = self.after_space(end);
            if self.at(colon) != Some(b':') {
                return None;
            }
            let start = self.after_space(colon + 1);
            let (value, end) = self.value(start)?;
            let key = if parent.is_empty() {
                name
            } else {
                format!("{parent}.{name}")
            };
            let is_open = value.is_object() && depth < 3;
            self.found.push(Property {
                key: key.clone(),
                line,
                value,
                parent: parent.to_owned(),
            });
            if is_open {
                self.object(start, &key, depth + 1)?;
            }
            place = self.after_space(end);
            match self.at(place)? {
                b',' => place = self.after_space(place + 1),
                b'}' => return Some(()),
                _ => return None,
            }
        }
    }
}
