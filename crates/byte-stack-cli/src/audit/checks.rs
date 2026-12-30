//! The checks that need no reader: files that nothing names, references to nothing, and size limits.

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

use byte_stack_core::rx::{lines, rx, strip};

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

/// The longest description that every host shows in full, in characters.
const DESCRIPTION_LIMIT: usize = 1024;
/// The characters of all descriptions together that a host lists before it shortens them.
pub(super) const DESCRIPTION_BUDGET: i64 = 8000;
/// The longest body of a `SKILL.md`, in lines.
const BODY_LIMIT: usize = 500;
/// The longest reference file without a contents list, in lines.
const REFERENCE_LIMIT: usize = 100;

pub(super) const UNREFERENCED: &str = "No plugin file names this file. Callers outside the plugin and repo overrides are not checked.";

/// Files that list others without using them.
const NON_REFERRERS: [&str; 2] = ["CHANGELOG.md", "NOTICE"];

/// Folders whose files are found by their place, not by a name in a text.
const LOADED_BY_FOLDER: [&str; 2] = ["skills/bmode/references/briefs/", "skills/bmode/playbooks/"];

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
    value: &'t str,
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
        let entries = rows[1..=end]
            .iter()
            .zip(2..)
            .filter(|(row, _)| !row.starts_with([' ', '\t', '#']))
            .filter_map(|(row, line)| {
                let (key, value) = row.split_once(':')?;
                Some(Entry {
                    line,
                    key: strip(key),
                    value: unquoted(strip(value)),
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

    fn description_chars(&self) -> usize {
        self.entries
            .iter()
            .rfind(|entry| entry.key == "description")
            .map_or(0, |entry| entry.value.chars().count())
    }

    /// Returns the bare skill names that a playbook declares: the line, the name, and whether it is optional.
    fn declared_skills(&self) -> impl Iterator<Item = (usize, &'t str, bool)> {
        self.entries
            .iter()
            .filter(|entry| matches!(entry.key, "skills" | "principles" | "optional-companions"))
            .flat_map(|entry| {
                let optional = entry.key == "optional-companions";
                entry
                    .value
                    .split(',')
                    .map(strip)
                    .filter(|name| !name.is_empty() && !name.contains(':'))
                    .map(move |name| (entry.line, name, optional))
            })
    }
}

fn unquoted(value: &str) -> &str {
    ['"', '\'']
        .iter()
        .find_map(|&quote| value.strip_prefix(quote)?.strip_suffix(quote))
        .unwrap_or(value)
}

/// Returns the skills that a playbook of the snapshot declares.
pub(super) fn declared_skills<'f>(files: &'f Files, playbook: &str) -> BTreeSet<&'f str> {
    let text = files.text(&playbook_path(playbook)).unwrap_or_default();
    let head = Head::parse(text);
    head.declared_skills().map(|(_, name, _)| name).collect()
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
            check_markdown(files, &skills, path, text, &mut findings);
        }
    }
    let total: usize = heads.values().map(Head::description_chars).sum();
    let total = i64::try_from(total).unwrap_or(i64::MAX);
    if scope.full && total > DESCRIPTION_BUDGET {
        findings.push(size(
            "skills",
            format!(
                "Total description text is {total} characters across {} skills (listing budget {DESCRIPTION_BUDGET}).",
                skills.len()
            ),
            "Trim skill descriptions if listings truncate.",
        ));
    }
    findings.sort_by(|a, b| {
        (a.severity, &a.path, a.line, &a.kind, &a.problem)
            .cmp(&(b.severity, &b.path, b.line, &b.kind, &b.problem))
    });
    Static {
        total_skills: i64::try_from(skills.len()).unwrap_or(i64::MAX),
        description_chars: total,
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
    let (chars, rows) = (head.description_chars(), head.body_lines);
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

/// Finds the skills that a playbook declares and the plugin does not have.
fn undeclared(files: &Files, skills: &BTreeSet<String>, path: &str) -> Vec<Finding> {
    let text = files.text(path).unwrap_or_default();
    let rows = lines(text);
    Head::parse(text)
        .declared_skills()
        .filter(|(_, name, _)| !skills.contains(*name))
        .map(|(line, name, optional)| {
            dangling(
                path,
                (line, rows[line - 1]),
                optional,
                format!("Declared skill `{name}` is not bundled."),
                "Add the skill or fix the frontmatter name.".to_owned(),
            )
        })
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
