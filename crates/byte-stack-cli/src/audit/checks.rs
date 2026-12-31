//! The checks that need no reader: files that nothing names, references to nothing, size limits, and how hosts invoke
//! each skill.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use byte_stack_core::assets::{Scalar, listed_skills, parse_scalar};
use byte_stack_core::rx::{lines, rx, strip};

use super::PLUGIN;
use super::state::{Finding, Severity, Static};

rx!(ASSET_REF = r"(?<![A-Za-z0-9_./:-])(?:references|scripts)/([A-Za-z0-9_./-]+)");
rx!(SKILL_REF = r"`byte-stack:([a-z0-9][a-z0-9-]*)`");
rx!(OPTIONAL = r"(?i)\boptional\b");
rx!(NOT_OPTIONAL = r"(?i)\b(?:(?:not|never|isn['’]t|aren['’]t|no\s+longer)\s+|non-)optional\b");
rx!(EXTERNAL_REPO = concat!(
    r"(?i)\b(?:home|target|other|external|consumer)\s+repo(?:sitory)?\b",
    r"|\b(?:in|of|from)\s+another\s+repo(?:sitory)?\b",
    r"|\brepo(?:sitory)?\s+has\b"
));
rx!(LIST_ITEM = r"^\s*(?:[-*+]|\d+\.)\s+");
rx!(SENTENCE_GAP = r"(?<=[.!?])\s+");
rx!(CONTENTS = r"(?im)^(?:##+\s+(?:table of\s+)?contents\b|contents:)");

rx!(TRIGGER = concat!(
    r"(?i)\buse\s+(?:when(?:ever)?|for|to|on|before|after|if|as|this|it)\b",
    r"|\bwhen\s+(?:asked|the\s+user)\b|\btriggers?\s+(?:on|when)\b"
));
rx!(SLASH_COMMAND = r"(?<![A-Za-z0-9_./-])/[a-z][a-z0-9-]*(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])");

/// The longest description of one skill, in characters. Hosts put every description in the context of each session.
const DESCRIPTION_LIMIT: usize = 250;
/// The most characters for all descriptions together.
pub(super) const DESCRIPTION_BUDGET: i64 = 5000;
/// The most characters for the descriptions of the skills that the model may start by itself.
pub(super) const MODEL_INVOCABLE_BUDGET: i64 = 3000;
/// The most bytes that one playbook makes an agent read: the playbook, and the skills and principles that it requires.
///
/// The largest one, `refactoring.md`, took 16,251 bytes when this limit was set. The room above it is small on
/// purpose, so that text which every run of a playbook loads can't grow unnoticed.
const PLAYBOOK_LIMIT: usize = 17_000;
/// Skill names that a host already uses for a command of its own.
const HOST_COMMANDS: [&str; 4] = ["compact", "grill-me", "plan", "swarm"];
/// The longest body of a `SKILL.md`, in lines.
const BODY_LIMIT: usize = 500;
/// The longest reference file without a contents list, in lines.
const REFERENCE_LIMIT: usize = 100;

pub(super) const UNREFERENCED: &str = "No plugin file names this file. Callers outside the plugin and repo overrides are not checked.";

/// Files that list others without using them.
const NON_REFERRERS: [&str; 2] = ["CHANGELOG.md", "NOTICE"];

/// Folders whose files are found by their place, not by a name in a text.
const LOADED_BY_FOLDER: [&str; 3] = [
    "skills/bmode/references/briefs/",
    PRINCIPLES,
    "skills/bmode/playbooks/",
];

/// The folder of the principle cards. A playbook names a card by its file name without `.md`.
const PRINCIPLES: &str = "skills/bmode/references/principles/";

/// The files of the plugin's snapshot by path, with the text of each file that is UTF-8 without a NUL.
#[derive(Debug, Default)]
pub(super) struct Files(pub(super) BTreeMap<String, Option<String>>);

impl Files {
    pub(super) fn text(&self, path: &str) -> Option<&str> {
        self.0.get(path)?.as_deref()
    }

    /// Lists the Markdown files below a folder. The folder's name ends with `/`.
    pub(super) fn markdown<'f>(&'f self, folder: &'f str) -> impl Iterator<Item = &'f str> {
        self.0.keys().map(String::as_str).filter(move |path| {
            path.starts_with(folder) && Path::new(path).extension().is_some_and(|kind| kind == "md")
        })
    }

    pub(super) fn skills(&self) -> BTreeSet<String> {
        self.0
            .keys()
            .filter_map(|path| path.strip_prefix("skills/")?.strip_suffix("/SKILL.md"))
            .filter(|name| !name.contains('/'))
            .map(str::to_owned)
            .collect()
    }

    fn has(&self, path: &str) -> bool {
        let folder = format!("{path}/");
        self.0.contains_key(path)
            || self
                .0
                .range(folder.clone()..)
                .next()
                .is_some_and(|(next, _)| next.starts_with(&folder))
    }
}

/// What to audit.
#[derive(Debug)]
pub(super) struct Scope<'s> {
    pub(super) skills: Vec<String>,
    pub(super) full: bool,
    /// One playbook of bmode, or an empty text.
    pub(super) playbook: &'s str,
}

/// One `key: value` line of a frontmatter.
struct Entry<'t> {
    line: usize,
    key: &'t str,
    /// `None` for a value that is not a scalar on one line, such as a list or a text that goes on in the next line.
    value: Option<Scalar<'t>>,
}

/// The frontmatter of a file, and the number of lines after it.
///
/// It accepts what the strict parser of the assets refuses, because an audit has to report on a broken file too.
struct Head<'t> {
    entries: Vec<Entry<'t>>,
    body_lines: usize,
}

impl<'t> Head<'t> {
    fn parse(text: &'t str) -> Self {
        let rows = lines(text);
        let end = match rows.split_first() {
            Some((first, rest)) if strip(first) == "---" => {
                rest.iter().position(|row| strip(row) == "---")
            }
            _ => None,
        };
        let Some(end) = end else {
            return Self {
                entries: Vec::new(),
                body_lines: rows.len(),
            };
        };
        let front = &rows[1..=end];
        let entries = front
            .iter()
            .zip(2..)
            .filter(|(row, _)| !row.starts_with([' ', '\t', '#']))
            .filter_map(|(row, line)| {
                let (key, value) = row.split_once(':')?;
                Some(Entry {
                    line,
                    key: strip(key),
                    value: parse_scalar(value)
                        .ok()
                        .filter(|_| !goes_on(&front[line - 1..])),
                })
            })
            .collect();
        let body = &rows[end + 2..];
        let ends_empty = body.last().is_some_and(|row| row.is_empty());
        Self {
            entries,
            body_lines: body.len() - usize::from(ends_empty),
        }
    }

    fn entry(&self, key: &str) -> Option<&Entry<'t>> {
        self.entries.iter().rfind(|entry| entry.key == key)
    }

    /// Returns the description as a host reads it, without its quotes, escapes and comment.
    ///
    /// It is empty when the file has none, and when [`invocation`] reports that the audit can't read it.
    fn description(&self) -> &str {
        self.entry("description")
            .and_then(|entry| entry.value.as_ref())
            .map_or("", Scalar::as_str)
    }

    /// Reports whether only the user can start the skill. `None` means that the file does not say so.
    fn is_manual_only(&self) -> Option<bool> {
        flag(self.entry("disable-model-invocation")?.value.as_ref()?)
    }

    /// Returns the entries of a playbook that list skills or principles.
    fn skill_lists(&self) -> impl Iterator<Item = &Entry<'t>> {
        self.entries
            .iter()
            .filter(|entry| matches!(entry.key, "skills" | "principles" | "optional-companions"))
    }

    /// Returns the names of this plugin's skills and principles that a playbook declares, each with its entry.
    fn declared_skills(&self) -> impl Iterator<Item = (&Entry<'t>, &str)> {
        self.skill_lists()
            .filter_map(|entry| Some((entry, entry.value.as_ref()?.as_str())))
            .flat_map(|(entry, names)| {
                names
                    .split(',')
                    .map(strip)
                    .map(own_name)
                    .filter(|name| !name.is_empty() && !name.contains(':'))
                    .map(move |name| (entry, name))
            })
    }
}

/// Drops the name of this plugin from `byte-stack:<name>`.
fn own_name(name: &str) -> &str {
    name.strip_prefix(PLUGIN)
        .and_then(|rest| rest.strip_prefix(':'))
        .unwrap_or(name)
}

/// Reports whether a value goes on in the rows after it, as a nested map, a list or more text.
fn goes_on(after: &[&str]) -> bool {
    after
        .iter()
        .find(|row| !matches!(strip(row).chars().next(), None | Some('#')))
        .is_some_and(|row| row.starts_with([' ', '\t', '-']))
}

/// Reads a YAML boolean. A quoted value is text, not a boolean.
fn flag(value: &Scalar<'_>) -> Option<bool> {
    match value {
        Scalar::Plain(text) => text.parse().ok(),
        Scalar::Quoted(_) | Scalar::YamlQuoted(_) => None,
    }
}

/// Reports whether a YAML value is a scalar on one line that holds text. A null does not.
fn has_text(value: &str) -> bool {
    match parse_scalar(value) {
        Ok(Scalar::Plain(text)) => !matches!(text, "" | "~" | "null"),
        Ok(text) => !strip(text.as_str()).is_empty(),
        Err(_) => false,
    }
}

/// Reports whether a YAML list on one line has an item.
fn has_item(value: &str) -> bool {
    strip(value)
        .strip_prefix('[')
        .is_some_and(|items| !strip(items).is_empty() && !strip(items).starts_with(']'))
}

/// The keys that `interface` must fill in for Codex. Any one name of a group is enough.
const INTERFACE_KEYS: [&[&str]; 3] = [
    &["display_name"],
    &["short_description"],
    &["default_prompt", "default_prompts"],
];

/// What a skill's `agents/openai.yaml` tells Codex.
#[derive(Default)]
struct CodexMetadata<'t> {
    has_interface: bool,
    /// The keys of `interface` that hold text.
    filled: BTreeSet<&'t str>,
    allows_implicit: Option<bool>,
}

impl<'t> CodexMetadata<'t> {
    /// Reads the direct children of the top-level `interface` and `policy` blocks.
    fn parse(text: &'t str) -> Self {
        let mut found = Self::default();
        let mut block = "";
        let mut child_indent = None;
        // The key that a list item on the next row belongs to.
        let mut list_key = "";
        for row in lines(text) {
            let content = strip(row);
            if content.is_empty() || content.starts_with('#') {
                continue;
            }
            let indent = row.len() - row.trim_start().len();
            if indent > 0
                && let Some(item) = content.strip_prefix("- ")
            {
                if (block, list_key) == ("interface", "default_prompts") && has_text(item) {
                    found.filled.insert(list_key);
                }
                continue;
            }
            let Some((key, value)) = content.split_once(':') else {
                continue;
            };
            let key = strip(key);
            list_key = "";
            if indent == 0 {
                (block, child_indent) = (key, None);
                continue;
            }
            if *child_indent.get_or_insert(indent) != indent {
                continue;
            }
            list_key = key;
            match (block, key) {
                ("interface", _) => {
                    found.has_interface = true;
                    if has_text(value) || (key == "default_prompts" && has_item(value)) {
                        found.filled.insert(key);
                    }
                }
                ("policy", "allow_implicit_invocation") => {
                    found.allows_implicit = parse_scalar(value).as_ref().ok().and_then(flag);
                }
                _ => {}
            }
        }
        found
    }

    /// Returns the first name of each group in [`INTERFACE_KEYS`] that has no text.
    fn missing_interface_keys(&self) -> Vec<String> {
        INTERFACE_KEYS
            .iter()
            .filter(|names| !names.iter().any(|name| self.filled.contains(name)))
            .map(|names| format!("`{}`", names[0]))
            .collect()
    }
}

/// Returns the skills that a playbook of the snapshot declares.
pub(super) fn declared_skills(files: &Files, playbook: &str) -> BTreeSet<String> {
    let text = files.text(&playbook_path(playbook)).unwrap_or_default();
    let head = Head::parse(text);
    head.declared_skills()
        .map(|(_, name)| name.to_owned())
        .collect()
}

pub(super) fn playbook_path(playbook: &str) -> String {
    format!("skills/bmode/playbooks/{playbook}.md")
}

/// Finds a word in a text, with no name character before or after it. A dot counts as one where `dots` says so.
fn holds(text: &str, word: &str, dots: (bool, bool)) -> bool {
    let name_char = |byte: Option<&u8>, dot: bool| {
        byte.is_some_and(|&byte| {
            byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-') || (dot && byte == b'.')
        })
    };
    let bytes = text.as_bytes();
    text.match_indices(word).any(|(at, _)| {
        !name_char(
            at.checked_sub(1).and_then(|before| bytes.get(before)),
            dots.0,
        ) && !name_char(bytes.get(at + word.len()), dots.1)
    })
}

/// Reports whether a text names the file `skills/<skill>/<kind>/<rest>` in one of the ways that skills use.
fn is_named(path: &str, text: &str) -> bool {
    let Some(local) = path.splitn(3, '/').nth(2) else {
        return false;
    };
    let file = Path::new(path);
    let name = |part: Option<&std::ffi::OsStr>| {
        part.and_then(std::ffi::OsStr::to_str)
            .unwrap_or_default()
            .to_owned()
    };
    let stem = name(file.file_stem());
    let key = local
        .strip_suffix(".md")
        .filter(|_| local.starts_with("references/"));
    holds(text, local, (false, true))
        || holds(text, &name(file.file_name()), (true, true))
        || key.is_some_and(|key| holds(text, key, (true, true)))
        || (stem.contains(['-', '_']) && holds(text, &stem, (false, false)))
}

/// Reports a reference that stands for a family of files, such as `references/NAME.md`.
fn is_placeholder(rest: &str) -> bool {
    let all_caps = |part: &str| {
        part.len() > 1
            && part.bytes().any(|byte| byte.is_ascii_uppercase())
            && !part.bytes().any(|byte| byte.is_ascii_lowercase())
    };
    rest.contains("...")
        || rest
            .split('/')
            .any(|part| part.is_empty() || all_caps(part))
}

/// Resolves `.` and `..` in a path of the snapshot, or returns `None` when it leaves the plugin.
fn resolved(path: &str) -> Option<String> {
    let mut parts = Vec::new();
    for part in path.split('/') {
        match part {
            "." => {}
            ".." => {
                parts.pop()?;
            }
            name => parts.push(name),
        }
    }
    Some(parts.join("/"))
}

fn is_bundled(files: &Files, skill: &str, reference: &str) -> bool {
    let name = reference.rsplit('/').next().unwrap_or_default();
    let is_key = reference.starts_with("references/") && !name.contains('.');
    [skill, "bmode"].into_iter().any(|owner| {
        resolved(&format!("skills/{owner}/{reference}")).is_some_and(|path| {
            files.has(&path) || (is_key && files.0.contains_key(&format!("{path}.md")))
        })
    })
}

pub(super) fn is_fence(line: &str) -> bool {
    let line = strip(line);
    line.starts_with("```") || line.starts_with("~~~")
}

/// Returns the paragraph or list item around each line. A line in a code block has an empty one.
fn paragraphs(rows: &[&str]) -> Vec<String> {
    let mut found = vec![String::new(); rows.len()];
    let mut block: Vec<usize> = Vec::new();
    let mut in_fence = false;
    let mut close = |block: &mut Vec<usize>| {
        let texts: Vec<&str> = block.iter().map(|&at| strip(rows[at])).collect();
        let text = texts.join(" ");
        for at in block.drain(..) {
            found[at].clone_from(&text);
        }
    };
    for (at, row) in rows.iter().enumerate() {
        let fence = is_fence(row);
        in_fence ^= fence;
        if fence || in_fence || strip(row).is_empty() {
            close(&mut block);
            continue;
        }
        if LIST_ITEM.is_match(row, false) {
            close(&mut block);
        }
        block.push(at);
    }
    close(&mut block);
    found
}

/// Returns the sentence of a paragraph that holds a reference, or the whole paragraph.
fn sentence<'p>(paragraph: &'p str, reference: &str) -> &'p str {
    let mut start = 0;
    let gaps = SENTENCE_GAP.spans(paragraph).unwrap_or_default();
    let end = paragraph.len()..paragraph.len();
    for gap in gaps.into_iter().chain([end]) {
        let text = &paragraph[start..gap.start];
        if text.contains(reference) {
            return text;
        }
        start = gap.end;
    }
    paragraph
}

/// Reports a sentence that calls its reference optional. A name in the sentence does not count.
fn is_optional(sentence: &str) -> bool {
    [&SKILL_REF, &ASSET_REF, &NOT_OPTIONAL]
        .into_iter()
        .try_fold(sentence.to_owned(), |text, pattern| {
            pattern.replace(&text, |_| Some(""))
        })
        .is_some_and(|prose| OPTIONAL.is_match(&prose, false))
}

fn finding(kind: &str, severity: Severity, path: &str, line: usize, problem: String) -> Finding {
    Finding {
        evidence: "static",
        kind: kind.to_owned(),
        severity,
        path: path.to_owned(),
        line: i64::try_from(line).unwrap_or(i64::MAX),
        problem,
        ..Finding::default()
    }
}

fn size(path: &str, problem: String, proposed: &str) -> Finding {
    Finding {
        proposed: proposed.to_owned(),
        ..finding("size", Severity::Info, path, 1, problem)
    }
}

/// Makes the finding for a name that leads nowhere. `row` is the line that holds it.
fn dangling(
    path: &str,
    (line, row): (usize, &str),
    is_optional: bool,
    problem: String,
    fix: String,
) -> Finding {
    let (severity, proposed) = if is_optional {
        (Severity::Info, "None: marked optional.".to_owned())
    } else {
        (Severity::Low, fix)
    };
    Finding {
        proposed,
        quote: strip(row).to_owned(),
        ..finding("dangling reference", severity, path, line, problem)
    }
}

pub(super) fn run(files: &Files, scope: &Scope<'_>) -> Static {
    let skills = files.skills();
    let mut findings = Vec::new();
    // One playbook can't prove that a shared file is unused.
    if scope.playbook.is_empty() {
        findings.extend(unreferenced(files, scope));
    }
    let heads: BTreeMap<&str, Head<'_>> = skills
        .iter()
        .map(|skill| {
            let text = files.text(&format!("skills/{skill}/SKILL.md"));
            (skill.as_str(), Head::parse(text.unwrap_or_default()))
        })
        .collect();
    for skill in &scope.skills {
        if let Some(head) = heads.get(skill.as_str()) {
            findings.extend(skill_sizes(skill, head));
            findings.extend(invocation(files, skill, head));
        }
    }
    let paths: Vec<String> = if scope.playbook.is_empty() {
        scope
            .skills
            .iter()
            .flat_map(|skill| {
                let folder = format!("skills/{skill}/");
                files
                    .markdown(&folder)
                    .map(str::to_owned)
                    .collect::<Vec<_>>()
            })
            .collect()
    } else {
        let path = playbook_path(scope.playbook);
        findings.extend(undeclared(files, &skills, &path));
        vec!["skills/bmode/SKILL.md".to_owned(), path]
    };
    for path in &paths {
        if let Some(text) = files.text(path) {
            findings.extend(playbook_size(files, path, text));
            check_markdown(files, &skills, path, text, &mut findings);
        }
    }
    let chars = |model_only: bool| {
        let counted = heads
            .values()
            .filter(|head| !model_only || head.is_manual_only() != Some(true));
        i64::try_from(
            counted
                .map(|head| head.description().chars().count())
                .sum::<usize>(),
        )
        .unwrap_or(i64::MAX)
    };
    let (total, model_invocable) = (chars(false), chars(true));
    if scope.full && total > DESCRIPTION_BUDGET {
        findings.push(size(
            "skills",
            format!(
                "Total description text is {total} characters across {} skills (listing budget {DESCRIPTION_BUDGET}).",
                skills.len()
            ),
            "Trim skill descriptions.",
        ));
    }
    if scope.full && model_invocable > MODEL_INVOCABLE_BUDGET {
        findings.push(size(
            "skills",
            format!(
                "Model-invocable description text is {model_invocable} characters (budget {MODEL_INVOCABLE_BUDGET})."
            ),
            "Trim these descriptions, or make a skill that the user starts manual-only.",
        ));
    }
    findings.sort_by(|a, b| {
        (a.severity, &a.path, a.line, &a.kind, &a.problem)
            .cmp(&(b.severity, &b.path, b.line, &b.kind, &b.problem))
    });
    Static {
        total_skills: i64::try_from(skills.len()).unwrap_or(i64::MAX),
        description_chars: total,
        model_invocable_chars: model_invocable,
        findings,
    }
}

/// Finds the reference files and scripts that no other file of the plugin names.
fn unreferenced(files: &Files, scope: &Scope<'_>) -> Vec<Finding> {
    let in_scope = |path: &str| {
        let parts: Vec<&str> = path.splitn(4, '/').collect();
        matches!(parts[..], ["skills", skill, "references" | "scripts", _]
            if scope.skills.iter().any(|target| target == skill))
            && !LOADED_BY_FOLDER
                .iter()
                .any(|folder| path.starts_with(folder))
    };
    files
        .0
        .keys()
        .filter(|path| in_scope(path))
        .filter(|path| {
            !files.0.iter().any(|(other, text)| {
                other != *path
                    && !NON_REFERRERS.contains(&other.as_str())
                    && text.as_deref().is_some_and(|text| is_named(path, text))
            })
        })
        .map(|path| Finding {
            proposed: format!("Remove `{path}` after confirming no external caller uses it."),
            removal_label: "unreferenced".to_owned(),
            ..finding(
                "unreferenced file",
                Severity::Low,
                path,
                1,
                UNREFERENCED.to_owned(),
            )
        })
        .collect()
}

fn skill_sizes(skill: &str, head: &Head<'_>) -> Vec<Finding> {
    let path = format!("skills/{skill}/SKILL.md");
    let (chars, rows) = (head.description().chars().count(), head.body_lines);
    let mut found = Vec::new();
    if chars > DESCRIPTION_LIMIT {
        found.push(size(
            &path,
            format!("Description is {chars} characters (limit {DESCRIPTION_LIMIT})."),
            "Trim description text.",
        ));
    }
    if rows > BODY_LIMIT {
        found.push(size(
            &path,
            format!("SKILL.md body is {rows} lines (limit {BODY_LIMIT})."),
            "Move detail into references/ files.",
        ));
    }
    found
}

/// Checks how much text a playbook makes an agent read. The agent opens an optional companion only when it needs one, so
/// that text does not count.
fn playbook_size(files: &Files, path: &str, text: &str) -> Vec<Finding> {
    let mut found = Vec::new();
    if !path.starts_with("skills/bmode/playbooks/") {
        return found;
    }
    let mut bytes = text.len();
    // `assets expand` refuses a list with a bad name, and `undeclared` reports it.
    for (section, skill) in listed_skills(text).unwrap_or_default() {
        if section == "optional-companions" {
            continue;
        }
        if !skill.is_in(Some(PLUGIN)) {
            found.push(size(
                path,
                format!(
                    "The playbook requires `{skill}`, and an audit can't count the bytes of another plugin."
                ),
                "List it under optional-companions.",
            ));
            continue;
        }
        let file = if section == "principles" {
            format!("{PRINCIPLES}{}.md", skill.slug)
        } else {
            format!("skills/{}/SKILL.md", skill.slug)
        };
        bytes += files.text(&file).map_or(0, str::len);
    }
    if bytes > PLAYBOOK_LIMIT {
        found.push(size(
            path,
            format!(
                "The playbook and what it requires are {bytes} bytes (limit {PLAYBOOK_LIMIT})."
            ),
            "Trim these files, or require fewer skills and principles.",
        ));
    }
    found
}

fn invocation_finding(path: &str, line: usize, problem: String, fix: String) -> Finding {
    Finding {
        proposed: fix,
        ..finding("invocation", Severity::Low, path, line, problem)
    }
}

/// Finds what makes a host start a skill at the wrong time, or show it under the wrong name.
fn invocation(files: &Files, skill: &str, head: &Head<'_>) -> Vec<Finding> {
    let path = format!("skills/{skill}/SKILL.md");
    let mut found = Vec::new();
    if HOST_COMMANDS.contains(&skill) {
        found.push(invocation_finding(
            &path,
            1,
            format!("Skill name `{skill}` is a command that a host already has."),
            "Rename the skill.".to_owned(),
        ));
    }
    let manual_only = head.is_manual_only();
    if manual_only.is_none() {
        found.push(invocation_finding(
            &path,
            1,
            "The frontmatter does not set `disable-model-invocation` to `true` or `false`."
                .to_owned(),
            "Set `disable-model-invocation` explicitly.".to_owned(),
        ));
    }
    found.extend(codex_metadata(files, skill, manual_only));
    let description = head.entry("description");
    let line = description.map_or(1, |entry| entry.line);
    if description.is_some_and(|entry| entry.value.is_none()) {
        found.push(invocation_finding(
            &path,
            line,
            "The description is not a YAML text on one line, so its length is not counted."
                .to_owned(),
            "Write the description on one line, in double quotes if it holds `: ` or ` #`."
                .to_owned(),
        ));
    } else if let Some(manual_only) = manual_only {
        found.extend(
            description_problems(skill, head.description(), manual_only)
                .into_iter()
                .map(|(problem, fix)| invocation_finding(&path, line, problem, fix)),
        );
    }
    found
}

/// Compares a skill's `agents/openai.yaml` with its frontmatter.
fn codex_metadata(files: &Files, skill: &str, manual_only: Option<bool>) -> Vec<Finding> {
    let path = format!("skills/{skill}/agents/openai.yaml");
    let Some(text) = files.text(&path) else {
        return vec![invocation_finding(
            &format!("skills/{skill}/SKILL.md"),
            1,
            "The skill has no `agents/openai.yaml`.".to_owned(),
            format!("Add `{path}` with `interface` and `policy` blocks."),
        )];
    };
    let metadata = CodexMetadata::parse(text);
    let mut found = Vec::new();
    let missing = metadata.missing_interface_keys();
    let interface_problem = if !metadata.has_interface {
        Some("The file has no `interface` block.".to_owned())
    } else if !missing.is_empty() {
        Some(format!(
            "The `interface` block has no text for {}.",
            missing.join(", ")
        ))
    } else {
        None
    };
    found.extend(interface_problem.map(|problem| {
        invocation_finding(
            &path,
            1,
            problem,
            "Fill in `display_name`, `short_description` and `default_prompt` under `interface`, each on one line."
                .to_owned(),
        )
    }));
    if let Some(manual_only) = manual_only
        && metadata.allows_implicit != Some(!manual_only)
    {
        let wanted = !manual_only;
        found.push(invocation_finding(
            &path,
            1,
            format!(
                "`policy.allow_implicit_invocation` is not `{wanted}`, but `disable-model-invocation` is `{manual_only}`."
            ),
            format!("Set `policy.allow_implicit_invocation: {wanted}`."),
        ));
    }
    found
}

/// Returns each problem of a description with its fix.
fn description_problems(
    skill: &str,
    description: &str,
    manual_only: bool,
) -> Vec<(String, String)> {
    let mut found = Vec::new();
    let has_trigger = TRIGGER.is_match(description, false);
    if manual_only {
        let ending = format!("Manual only (/{skill}).");
        if !description.ends_with(&ending) {
            found.push((
                format!("The description of a manual-only skill does not end with `{ending}`."),
                format!("End the description with `{ending}`."),
            ));
        }
        if has_trigger {
            found.push((
                "The description of a manual-only skill has a trigger phrase.".to_owned(),
                "Say what the skill does, without a phrase such as `Use when`.".to_owned(),
            ));
        }
        return found;
    }
    if !has_trigger {
        found.push((
            "The description of a model-invocable skill has no trigger phrase.".to_owned(),
            "Add a phrase such as `Use when`.".to_owned(),
        ));
    }
    if SLASH_COMMAND.is_match(description, false) {
        found.push((
            "The description of a model-invocable skill names a slash command.".to_owned(),
            "Name the skill without the slash.".to_owned(),
        ));
    }
    found
}

/// Finds the skills and principles that a playbook declares and the plugin does not have.
fn undeclared(files: &Files, skills: &BTreeSet<String>, path: &str) -> Vec<Finding> {
    let text = files.text(path).unwrap_or_default();
    let rows = lines(text);
    let head = Head::parse(text);
    let unreadable = head
        .skill_lists()
        .filter(|entry| entry.value.is_none())
        .map(|entry| {
            dangling(
                path,
                (entry.line, rows[entry.line - 1]),
                false,
                format!(
                    "The value of `{}` is not a YAML text on one line.",
                    entry.key
                ),
                "Write the names on one line, with commas between them.".to_owned(),
            )
        });
    head.declared_skills()
        .filter_map(|(entry, name)| {
            let (what, is_bundled) = if entry.key == "principles" {
                let card = format!("{PRINCIPLES}{name}.md");
                ("principle", files.0.contains_key(&card))
            } else {
                ("skill", skills.contains(name))
            };
            if is_bundled {
                return None;
            }
            Some(dangling(
                path,
                (entry.line, rows[entry.line - 1]),
                entry.key == "optional-companions",
                format!("Declared {what} `{name}` is not bundled."),
                format!("Add the {what} or fix the frontmatter name."),
            ))
        })
        .chain(unreadable)
        .collect()
}

fn check_markdown(
    files: &Files,
    skills: &BTreeSet<String>,
    path: &str,
    text: &str,
    findings: &mut Vec<Finding>,
) {
    let rows = lines(text);
    let mut parts = path.splitn(4, '/').skip(1);
    let skill = parts.next().unwrap_or_default();
    if parts.next() == Some("references")
        && rows.len() > REFERENCE_LIMIT
        && !CONTENTS.is_match(&rows[..40].join("\n"), false)
    {
        findings.push(size(
            path,
            format!("Reference is {} lines with no contents list.", rows.len()),
            "Add a short contents list near the top.",
        ));
    }
    let around = paragraphs(&rows);
    let mut in_fence = false;
    for ((row, paragraph), line) in rows.iter().zip(&around).zip(1..) {
        let fence = is_fence(row);
        in_fence ^= fence;
        if fence || in_fence {
            continue;
        }
        let mut seen = BTreeSet::new();
        for span in ASSET_REF.spans(row).unwrap_or_default() {
            let reference = row[span].trim_end_matches('.');
            let Some((folder, rest)) = reference.split_once('/') else {
                continue;
            };
            if is_placeholder(rest) || !seen.insert(reference) {
                continue;
            }
            let sentence = sentence(paragraph, reference);
            if (folder == "scripts" && EXTERNAL_REPO.is_match(sentence, false))
                || is_bundled(files, skill, reference)
            {
                continue;
            }
            findings.push(dangling(
                path,
                (line, row),
                is_optional(sentence),
                format!("Referenced asset `{reference}` is not bundled."),
                format!("Add `{reference}` or fix the reference."),
            ));
        }
        for groups in SKILL_REF.all_groups(row).unwrap_or_default() {
            let Some(name) = groups[1].clone().map(|span| &row[span]) else {
                continue;
            };
            if skills.contains(name) {
                continue;
            }
            let sentence = sentence(paragraph, &format!("byte-stack:{name}"));
            findings.push(dangling(
                path,
                (line, row),
                is_optional(sentence),
                format!("Referenced skill `byte-stack:{name}` does not exist."),
                "Fix or remove the skill name.".to_owned(),
            ));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MODEL: &str = "name: alpha\ndescription: Sort files. Use when asked to sort.\ndisable-model-invocation: false";
    const MANUAL: &str = "name: alpha\ndescription: Sort files. Manual only (/alpha).\ndisable-model-invocation: true";

    fn codex(allows: bool) -> String {
        format!(
            "interface:\n  display_name: \"Alpha\"\n  short_description: \"Sort files\"\n  default_prompt: \"Use $alpha to sort files.\"\n\npolicy:\n  allow_implicit_invocation: {allows}\n"
        )
    }

    fn plugin(files: &[(&str, &str)]) -> Files {
        Files(
            files
                .iter()
                .map(|(path, text)| ((*path).to_owned(), Some((*text).to_owned())))
                .collect(),
        )
    }

    fn audit(files: &Files, full: bool) -> Static {
        let skills = files.skills().into_iter().collect();
        run(
            files,
            &Scope {
                skills,
                full,
                playbook: "",
            },
        )
    }

    /// Returns the invocation problems of one skill, each as its file and its text.
    fn problems(skill: &str, front: &str, metadata: Option<&str>) -> Vec<String> {
        let path = format!("skills/{skill}/SKILL.md");
        let metadata_path = format!("skills/{skill}/agents/openai.yaml");
        let text = format!("---\n{front}\n---\nDo it.\n");
        let mut files = vec![(path.as_str(), text.as_str())];
        files.extend(metadata.map(|text| (metadata_path.as_str(), text)));
        audit(&plugin(&files), false)
            .findings
            .into_iter()
            .filter(|found| found.kind == "invocation")
            .map(|found| {
                assert_eq!(
                    (found.severity, found.removal_label.as_str()),
                    (Severity::Low, "")
                );
                format!("{}: {}", found.path, found.problem)
            })
            .collect()
    }

    fn assert_only(found: &[String], part: &str) {
        assert!(
            found.len() == 1 && found[0].contains(part),
            "{part}: {found:?}"
        );
    }

    #[test]
    fn a_consistent_skill_has_no_invocation_problem() {
        assert_eq!(problems("alpha", MODEL, Some(&codex(true))), [""; 0]);
        assert_eq!(problems("alpha", MANUAL, Some(&codex(false))), [""; 0]);
    }

    #[test]
    fn the_invocation_mode_must_be_an_explicit_boolean() {
        let without = MODEL.replace("\ndisable-model-invocation: false", "");
        for front in [
            without.clone(),
            format!("{without}\n# disable-model-invocation: false"),
            format!("{without}\nmetadata:\n  disable-model-invocation: false"),
            format!("{without}\ndisable-model-invocation: maybe"),
            format!("{without}\ndisable-model-invocation: \"false\""),
            format!("{without}\ndisable-model-invocation: \"true\""),
            format!("{without}\ndisable-model-invocation: 'false'"),
            format!("{without}\ndisable-model-invocation: 'true'"),
            format!("{without}\ndisable-model-invocation: \"false\" # the model may start it"),
            format!("{without}\ndisable-model-invocation: 'false' # the model may start it"),
            format!("{without}\ndisable-model-invocation:"),
            format!("{without}\ndisable-model-invocation: \"\""),
            format!("{without}\ndisable-model-invocation: # false"),
        ] {
            let found = problems("alpha", &front, Some(&codex(true)));
            assert_only(&found, "does not set `disable-model-invocation`");
        }
        for comment in [" # the model may start it", "\t# the model may start it"] {
            let front = format!("{MODEL}{comment}");
            assert_eq!(problems("alpha", &front, Some(&codex(true))), [""; 0]);
        }
        let front = format!("{MANUAL} # only a user may start it");
        assert_eq!(problems("alpha", &front, Some(&codex(false))), [""; 0]);
    }

    #[test]
    fn codex_metadata_must_exist_and_agree() {
        assert_only(
            &problems("alpha", MODEL, None),
            "has no `agents/openai.yaml`",
        );
        let policy = "policy:\n  allow_implicit_invocation: true\n";
        for no_interface in [
            policy.to_owned(),
            format!("# interface:\n{policy}"),
            format!("interface:\n{policy}"),
        ] {
            let found = problems("alpha", MODEL, Some(&no_interface));
            assert_only(&found, "openai.yaml: The file has no `interface` block");
        }
        let interface = codex(true).replace(&format!("\n{policy}"), "");
        for mismatch in [
            codex(false),
            interface.clone(),
            format!("{interface}policy:\n  # allow_implicit_invocation: true\n"),
            format!("{interface}allow_implicit_invocation: true\n"),
            format!("{interface}dependencies:\n  allow_implicit_invocation: true\n"),
            format!("{interface}policy:\n  products:\n    allow_implicit_invocation: true\n"),
        ] {
            let found = problems("alpha", MODEL, Some(&mismatch));
            assert_only(&found, "`policy.allow_implicit_invocation` is not `true`");
        }
        let found = problems("alpha", MANUAL, Some(&codex(true)));
        assert_only(&found, "`policy.allow_implicit_invocation` is not `false`");
    }

    /// Returns `agents/openai.yaml` with these rows under `interface`.
    fn with_interface(rows: &[&str]) -> String {
        let rows = rows.join("\n  ");
        format!("interface:\n  {rows}\npolicy:\n  allow_implicit_invocation: true\n")
    }

    const NAME: &str = "display_name: \"Alpha\"";
    const SHORT: &str = "short_description: \"Sort files\"";
    const PROMPT: &str = "default_prompt: \"Use $alpha to sort files.\"";

    #[test]
    fn each_required_interface_key_must_hold_text() {
        for (key, others) in [
            ("display_name", [SHORT, PROMPT]),
            ("short_description", [NAME, PROMPT]),
            ("default_prompt", [NAME, SHORT]),
        ] {
            let assert_missing = |rows: &[&str]| {
                let text = with_interface(&[rows, &others].concat());
                let found = problems("alpha", MODEL, Some(&text));
                assert_only(
                    &found,
                    &format!("openai.yaml: The `interface` block has no text for `{key}`."),
                );
            };
            assert_missing(&[]);
            assert_missing(&[&format!("# {key}: Alpha")]);
            assert_missing(&[&format!("{key}_: Alpha")]);
            assert_missing(&["nested:", &format!("  {key}: Alpha")]);
            assert_missing(&[&format!("{key}:"), "  nested: Alpha"]);
            for empty in [
                "",
                " \"\"",
                " ''",
                " \" \"",
                " # Alpha",
                " \"\" # Alpha",
                " ''\t# Alpha",
                " ~",
                " null",
                " \"Alpha",
                " 'Alpha",
                " [Alpha]",
            ] {
                assert_missing(&[&format!("{key}:{empty}")]);
            }
            for text in [
                "Alpha",
                "'Alpha'",
                "\"Alpha\" # shown in the picker",
                "Alpha # shown in the picker",
                "\"#1 sorter\"",
                "\"Sort: the files\"",
                "\"null\"",
            ] {
                let row = format!("{key}: {text}");
                let text = with_interface(&[&[row.as_str()], &others[..]].concat());
                assert_eq!(problems("alpha", MODEL, Some(&text)), [""; 0], "{text}");
            }
        }
        let found = problems("alpha", MODEL, Some(&with_interface(&["brand: \"Alpha\""])));
        assert_only(
            &found,
            "no text for `display_name`, `short_description`, `default_prompt`.",
        );
    }

    #[test]
    fn default_prompts_needs_an_item_with_text() {
        for rows in [
            &["default_prompts:", "  - \"$alpha sort\""][..],
            &["default_prompts:", "- \"$alpha sort\""],
            &["default_prompts: # examples", "  - $alpha sort # by name"],
            &["default_prompts:", "  - \"\"", "  - \"Sort: by name\""],
            &["default_prompts: [\"$alpha sort\"]"],
        ] {
            let text = with_interface(&[&[NAME, SHORT], rows].concat());
            assert_eq!(problems("alpha", MODEL, Some(&text)), [""; 0], "{text}");
        }
        for rows in [
            &["default_prompts:"][..],
            &["default_prompts: []"],
            &["default_prompts: [ ] # $alpha sort"],
            &["default_prompts:", "  -", "  - \"\"", "  - # $alpha sort"],
            &["default_prompts:", "examples:", "  - \"$alpha sort\""],
            &["default_prompts:", "  nested:", "    - \"$alpha sort\""],
            &["examples:", "  - default_prompts: \"$alpha sort\""],
        ] {
            let text = with_interface(&[&[NAME, SHORT], rows].concat());
            let found = problems("alpha", MODEL, Some(&text));
            assert_only(&found, "has no text for `default_prompt`.");
        }
        let outside = format!(
            "{}prompts:\n  default_prompts:\n    - \"$alpha sort\"\n",
            with_interface(&[NAME, SHORT])
        );
        let found = problems("alpha", MODEL, Some(&outside));
        assert_only(&found, "has no text for `default_prompt`.");
    }

    #[test]
    fn a_manual_only_description_ends_with_its_command_and_has_no_trigger() {
        let metadata = codex(false);
        let check = |description: &str| {
            let front =
                format!("name: alpha\ndescription: {description}\ndisable-model-invocation: true");
            problems("alpha", &front, Some(&metadata))
        };
        for ending in [
            "Sort files.",
            "Sort files. Manual only (/beta).",
            "Sort files. Manual only (/alpha). Fast.",
        ] {
            assert_only(&check(ending), "does not end with `Manual only (/alpha).`");
        }
        for trigger in [
            "Use when idle.",
            "use for lists.",
            "Use to sort.",
            "Use on lists.",
        ] {
            let found = check(&format!("{trigger} Manual only (/alpha)."));
            assert_only(&found, "has a trigger phrase");
        }
        for near in [
            "Not for docs (use docs-review).",
            "Reuse for life.",
            "Use fortran.",
        ] {
            assert_eq!(check(&format!("{near} Manual only (/alpha).")), [""; 0]);
        }
    }

    #[test]
    fn a_model_invocable_description_has_a_trigger_and_no_command() {
        let metadata = codex(true);
        let check = |description: &str| {
            let front =
                format!("name: alpha\ndescription: {description}\ndisable-model-invocation: false");
            problems("alpha", &front, Some(&metadata))
        };
        for none in [
            "Sort files.",
            "Reuse whenever.",
            "Not for docs (use docs-review).",
        ] {
            assert_only(&check(none), "has no trigger phrase");
        }
        for command in [
            "/alpha",
            "(/alpha)",
            "'/alpha'",
            "/alpha.",
            "/byte-stack:alpha",
        ] {
            let found = check(&format!("Use when asked for {command}"));
            assert_only(&found, "names a slash command");
        }
        for near in [
            "and/or",
            "a/b/c",
            "src/alpha.rs",
            "/tmp/x",
            "./alpha",
            "/alpha.md",
        ] {
            assert_eq!(
                check(&format!("Use when {near} is named.")),
                [""; 0],
                "{near}"
            );
        }
    }

    #[test]
    fn a_skill_can_not_take_the_name_of_a_host_command() {
        for (skill, is_taken) in [
            ("swarm", true),
            ("plan", true),
            ("compact", true),
            ("grill-me", true),
            ("byte-swarm", false),
            ("planner", false),
        ] {
            let found = problems(skill, MODEL, Some(&codex(true)));
            assert_eq!(!found.is_empty(), is_taken, "{skill}: {found:?}");
        }
    }

    #[test]
    fn a_description_is_checked_without_its_quotes_and_escapes() {
        let sizes = |description: &str| {
            let front = format!("---\ndescription: {description}\n---\n");
            audit(&plugin(&[("skills/a/SKILL.md", &front)]), true).description_chars
        };
        for (description, chars) in [
            ("a \"b\" 'c'", 9),
            (r#""a \"b\"""#, 5),
            (r#""\u00e9\\""#, 2),
            ("'it''s'", 4),
            ("it''s", 5),
            ("a \"b\" # note", 5),
            ("'it''s #1' # note", 7),
            (r##""\x41 \"#1\"" # note"##, 6),
        ] {
            assert_eq!(sizes(description), chars, "{description}");
        }
        let front = MANUAL.replace("\ndisable", " # note\ndisable");
        assert_eq!(problems("alpha", &front, Some(&codex(false))), [""; 0]);
        let front = MODEL.replace("Sort files. Use when", r#""Sort files. Use\twhen"#);
        let front = front.replace("to sort.", "to sort.\"");
        assert_eq!(problems("alpha", &front, Some(&codex(true))), [""; 0]);
    }

    #[test]
    fn a_description_that_the_audit_can_not_read_is_one_finding() {
        for description in [
            "\"Use when no end",
            "'Use when it''s",
            r#""Use when \q""#,
            "Use when: now",
            "[Use when]",
            "|\n  Use when asked.",
            "Use when\n  asked.",
            "Use when\n\n  # note\n  asked.",
            "\n  Use when asked.",
            "\"Use when\"\n  asked.",
        ] {
            let front = format!("disable-model-invocation: false\ndescription: {description}");
            let found = problems("alpha", &front, Some(&codex(true)));
            assert_only(&found, "The description is not a YAML text on one line");
        }
        let front = "description: Use when asked.\n  # note\n\ndisable-model-invocation: false";
        assert_eq!(problems("alpha", front, Some(&codex(true))), [""; 0]);
    }

    #[test]
    fn a_list_of_skills_that_the_audit_can_not_read_is_a_finding() {
        const UNREADABLE: &str = "The value of `skills` is not a YAML text on one line.";
        for (value, problem) in [
            ("alpha # note", None),
            ("\"alpha\"", None),
            ("beta", Some("Declared skill `beta` is not bundled.")),
            ("[alpha]", Some(UNREADABLE)),
            ("\n  - alpha", Some(UNREADABLE)),
            ("\n- alpha", Some(UNREADABLE)),
        ] {
            let path = playbook_path("p");
            let text = format!("---\nskills: {value}\n---\n");
            let files = plugin(&[("skills/alpha/SKILL.md", ""), (&path, &text)]);
            let found = undeclared(&files, &files.skills(), &path);
            let found: Vec<&str> = found.iter().map(|found| found.problem.as_str()).collect();
            assert_eq!(found, Vec::from_iter(problem), "{value}");
        }
    }

    #[test]
    fn the_description_limits_count_manual_only_text_apart() {
        let front = |mode: &str, chars: usize| {
            format!(
                "---\ndescription: {}\ndisable-model-invocation: {mode}\n---\n",
                "x".repeat(chars)
            )
        };
        let sizes = |full: bool, manual: usize, model: usize| {
            let (manual, model) = (front("true", manual), front("false", model));
            let checks = audit(
                &plugin(&[
                    ("skills/a/SKILL.md", &manual),
                    ("skills/b/SKILL.md", &model),
                ]),
                full,
            );
            let problems: Vec<String> = checks
                .findings
                .into_iter()
                .filter(|found| found.kind == "size")
                .map(|found| format!("{} {}", found.path, found.problem))
                .collect();
            (
                checks.description_chars,
                checks.model_invocable_chars,
                problems,
            )
        };
        assert_eq!(sizes(true, 250, 250), (500, 250, Vec::new()));
        let (_, _, over) = sizes(false, 250, 251);
        assert_only(
            &over,
            "skills/b/SKILL.md Description is 251 characters (limit 250)",
        );

        // A long manual-only text counts for the plugin's budget, but not for the model's.
        let count =
            |found: &[String], part: &str| found.iter().filter(|text| text.contains(part)).count();
        for (manual, model, totals) in [
            (2000, 3000, (0, 0)),
            (2001, 3000, (1, 0)),
            (0, 3001, (0, 1)),
        ] {
            let (_, _, found) = sizes(true, manual, model);
            let seen = (count(&found, "Total "), count(&found, "Model-invocable "));
            assert_eq!(seen, totals, "{manual} {model}: {found:?}");
        }
        let (_, _, found) = sizes(false, 2001, 3001);
        assert_eq!(
            count(&found, "skills Total") + count(&found, "skills Model"),
            0
        );
    }

    #[test]
    fn the_playbook_limit_counts_what_the_playbook_requires() {
        let head = "---\nskills: how\nprinciples: principle-a\noptional-companions: big\n---\n";
        let text = |length: usize| "x".repeat(length);
        let sizes = |playbook: usize, skill: usize, card: usize, scope: &str| {
            let playbook = head.to_owned() + &text(playbook - head.len());
            let files = plugin(&[
                ("skills/bmode/playbooks/p.md", &playbook),
                ("skills/bmode/SKILL.md", ""),
                ("skills/how/SKILL.md", &text(skill)),
                ("skills/big/SKILL.md", &text(PLAYBOOK_LIMIT)),
                (
                    "skills/bmode/references/principles/principle-a.md",
                    &text(card),
                ),
            ]);
            let skills = vec!["bmode".to_owned()];
            let scope = Scope {
                skills,
                full: false,
                playbook: scope,
            };
            let found = run(&files, &scope).findings;
            let found = found.into_iter().filter(|found| found.kind == "size");
            found.map(|found| found.problem).collect::<Vec<_>>()
        };
        for scope in ["", "p"] {
            assert_eq!(sizes(5_000, 6_000, 6_000, scope), Vec::<String>::new());
            for (playbook, skill, card) in [
                (5_001, 6_000, 6_000),
                (5_000, 6_001, 6_000),
                (5_000, 6_000, 6_001),
            ] {
                assert_only(
                    &sizes(playbook, skill, card, scope),
                    "requires are 17001 bytes (limit 17000)",
                );
            }
        }
    }

    #[test]
    fn a_name_with_the_plugin_before_it_counts_like_a_bare_one() {
        let long = "x".repeat(PLAYBOOK_LIMIT);
        let found = |lists: &str| {
            let files = plugin(&[
                (
                    "skills/bmode/playbooks/p.md",
                    &format!("---\n{lists}\n---\n"),
                ),
                ("skills/bmode/SKILL.md", ""),
                ("skills/how/SKILL.md", &long),
                ("skills/bmode/references/principles/principle-a.md", &long),
            ]);
            let problems = audit(&files, true).findings.into_iter();
            let problems = problems.filter(|found| found.path.ends_with("/p.md"));
            problems.map(|found| found.problem).collect::<Vec<_>>()
        };
        for lists in [
            "skills: byte-stack:how",
            "principles: byte-stack:principle-a",
        ] {
            assert_only(&found(lists), "(limit 17000)");
        }
        // The bytes of the other files still count.
        let both = found("skills: arch-skills:audit, byte-stack:how");
        assert_eq!(both.len(), 2, "{both:?}");
        for text in ["can't count the bytes of another plugin", "(limit 17000)"] {
            assert!(both.iter().any(|found| found.contains(text)), "{both:?}");
        }
        assert_eq!(
            found("optional-companions: arch-skills:audit, byte-stack:how"),
            Vec::<String>::new()
        );
    }

    #[test]
    fn a_principle_is_a_card_and_not_a_skill() {
        let playbook = "---\nskills: how\nprinciples: byte-stack:principle-a, how, byte-stack:principle-b\n---\n# P\n";
        let files = plugin(&[
            ("skills/bmode/SKILL.md", "# bmode\n"),
            ("skills/bmode/playbooks/p.md", playbook),
            ("skills/bmode/references/principles/principle-a.md", "# A\n"),
            (
                "skills/bmode/references/principles-old/principle-c.md",
                "# C\n",
            ),
            ("skills/how/SKILL.md", "# How\n"),
            ("skills/principle-b/SKILL.md", "# B\n"),
        ]);
        let scope = Scope {
            skills: vec!["bmode".to_owned()],
            full: false,
            playbook: "p",
        };
        let kind = |checks: Static, kind: &str| -> Vec<String> {
            let found = checks.findings.into_iter().filter(|it| it.kind == kind);
            found.map(|it| it.path + " " + &it.problem).collect()
        };
        let dangling = kind(run(&files, &scope), "dangling reference");
        assert_eq!(dangling.len(), 2, "{dangling:?}");
        assert!(dangling[0].contains("principle `how`"));
        assert!(dangling[1].contains("principle `principle-b`"));

        // Cards are found by their folder. A folder with a similar name gets no such pass.
        let unreferenced = kind(audit(&files, true), "unreferenced file");
        assert_only(&unreferenced, "principles-old/principle-c.md");
    }
}
