//! Checks a delegate's report against its role's template, and finds the report's summary.

use std::collections::BTreeSet;
use std::fmt;
use std::path::{Path, PathBuf};

use serde_json::Value;

use crate::fs_safe::read_bounded;
use crate::rx::{lines, rx, strip, unix_line_ends};

/// The most lines a `## Summary` block may have, from its first line with text to its last.
pub const SUMMARY_MAX: usize = 12;

/// The largest report that [`report_summary`] reads.
const MAX_REPORT: u64 = 2_000_000;

rx! { PLACE = r"[\w./-]+\.\w+:\d+" }
rx! { SLUG = r"(?<![\w-])principle-[a-z0-9]+(?:-[a-z0-9]+)*(?![\w-])" }
rx! { MEMORY = r"(?m)^[ \t]*[-*] \*\*Memory:\*\*[ \t]*(.*)$" }
rx! {
    MEMORY_VALUE = r#"(?i)\A(?:searched "[^"]+" in [^:]+: .*\w.*|tools unavailable\b.*|search failed: .*\w.*)\z"#
}
rx! { MEMORY_UNFILLED = r"<(query|project|ids used, or no match|reason)>" }
rx! { TEMPLATE_BLOCK = r"(?ms)^````markdown\n(.*?)^````" }
rx! { TEMPLATE_FIELD = r"(?m)^\*\*(Status|Verdict):\*\* (.+)$" }

/// Why a report has no valid summary.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SummaryProblem {
    /// No `## Summary` line stands outside a code fence.
    Missing,
    /// The block has no text.
    Empty,
    /// The block has this many lines, which is more than [`SUMMARY_MAX`].
    TooLong(usize),
}

impl fmt::Display for SummaryProblem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Missing => f.write_str("no ## Summary block"),
            Self::Empty => f.write_str("## Summary is empty"),
            Self::TooLong(lines) => {
                write!(f, "## Summary has {lines} lines; the cap is {SUMMARY_MAX}")
            }
        }
    }
}

impl std::error::Error for SummaryProblem {}

/// Where a summary is in its report. Lines count from 1.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SummaryBlock {
    /// The line of the heading.
    pub first: usize,
    /// The last line with text.
    pub last: usize,
}

/// Finds the `## Summary` block of a report.
///
/// The heading must be alone on its line and outside a code fence, because a filled brief quotes the report template.
/// The block ends at the next `## ` heading.
///
/// # Errors
///
/// Returns the reason when the report has no block or when the block is empty or too long.
///
/// # Examples
///
/// ```
/// use byte_stack_core::report::{SummaryBlock, summary_block};
///
/// let report = ["# Report", "## Summary", "", "All done.", "", "## Files"];
/// assert_eq!(summary_block(&report), Ok(SummaryBlock { first: 2, last: 4 }));
/// ```
pub fn summary_block<S: AsRef<str>>(report: &[S]) -> Result<SummaryBlock, SummaryProblem> {
    let mut fence: Option<&str> = None;
    for (at, line) in report.iter().enumerate() {
        let line = line.as_ref();
        if let Some(mark) = fence_mark(line)
            && fence.is_none_or(|open| mark.starts_with(open))
        {
            fence = fence.is_none().then_some(mark);
            continue;
        }
        let is_heading = line
            .strip_prefix("## Summary")
            .is_some_and(|rest| strip(rest).is_empty());
        if fence.is_some() || !is_heading {
            continue;
        }
        let rest = &report[at + 1..];
        let end = rest
            .iter()
            .position(|line| line.as_ref().starts_with("## "))
            .unwrap_or(rest.len());
        let has_text = |line: &S| !strip(line.as_ref()).is_empty();
        let start = rest[..end]
            .iter()
            .position(has_text)
            .ok_or(SummaryProblem::Empty)?;
        let end = rest[..end]
            .iter()
            .rposition(has_text)
            .map_or(end, |last| last + 1);
        return if end - start > SUMMARY_MAX {
            Err(SummaryProblem::TooLong(end - start))
        } else {
            Ok(SummaryBlock {
                first: at + 1,
                last: at + 1 + end,
            })
        };
    }
    Err(SummaryProblem::Missing)
}

/// Returns the run of backquotes or tildes that opens or closes a code fence.
fn fence_mark(line: &str) -> Option<&str> {
    let line = strip_start(line);
    ['`', '~']
        .into_iter()
        .map(|mark| &line[..line.len() - line.trim_start_matches(mark).len()])
        .find(|run| run.len() >= 3)
}

fn strip_start(line: &str) -> &str {
    line.trim_start_matches(crate::rx::is_space)
}

/// A report with a valid summary.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReportSummary {
    /// The report's path, from the root when the folder is.
    pub path: PathBuf,
    /// Every line of the report.
    pub lines: Vec<String>,
    /// Where the summary is.
    pub block: SummaryBlock,
}

/// Reads the summary of a Markdown report below a `runs` or `reports` folder.
///
/// Returns `None` for any other file, for a report over 2,000,000 bytes and for one without a valid summary.
#[must_use]
pub fn report_summary(path: &Path, cwd: &Path) -> Option<ReportSummary> {
    let path = cwd.join(path);
    let in_reports = path
        .parent()?
        .iter()
        .any(|part| part == "runs" || part == "reports");
    if path.extension().is_none_or(|ext| ext != "md") || !in_reports || !path.is_file() {
        return None;
    }
    let (bytes, more) = read_bounded(&path, MAX_REPORT).ok()?;
    if more {
        return None;
    }
    let text = unix_line_ends(String::from_utf8_lossy(&bytes).into_owned());
    let lines: Vec<String> = lines(&text).into_iter().map(str::to_owned).collect();
    let block = summary_block(&lines).ok()?;
    Some(ReportSummary { path, lines, block })
}

/// What a role's template asks of a report.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ReportSpec {
    /// The `## ` headings, in order.
    pub headings: Vec<String>,
    /// The name of the result line: `Status` or `Verdict`.
    pub label: String,
    /// The values that the result line may have.
    pub values: Vec<String>,
    /// Whether the summary needs a `**Memory:**` line.
    pub wants_memory: bool,
}

/// A template without a usable report block.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TemplateProblem {
    /// The template has no fenced Markdown report.
    NoReport,
    /// The template's report has no `**Status:**` or `**Verdict:**` line.
    NoResultLine,
}

impl fmt::Display for TemplateProblem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::NoReport => "template needs a fenced Markdown report",
            Self::NoResultLine => "template report needs a Status or Verdict line",
        })
    }
}

impl std::error::Error for TemplateProblem {}

impl ReportSpec {
    /// Reads the report block of a role's template.
    ///
    /// # Errors
    ///
    /// Returns the reason when the template has no report block or no result line.
    pub fn parse(template: &str) -> Result<Self, TemplateProblem> {
        let groups = TEMPLATE_BLOCK
            .groups(template)
            .ok_or(TemplateProblem::NoReport)?;
        let block = groups.get(1).copied().flatten().unwrap_or_default();
        let field = TEMPLATE_FIELD
            .groups(block)
            .ok_or(TemplateProblem::NoResultLine)?;
        let [_, Some(label), Some(values)] = field.as_slice() else {
            return Err(TemplateProblem::NoResultLine);
        };
        let block: Vec<&str> = block.split('\n').collect();
        Ok(Self {
            headings: block
                .iter()
                .filter_map(|line| line.strip_prefix("## "))
                .filter(|title| !title.is_empty())
                .map(str::to_owned)
                .collect(),
            label: (*label).to_owned(),
            values: values
                .split('|')
                .map(|value| strip(value).to_owned())
                .collect(),
            wants_memory: section(&block, |line| line == "## Summary")
                .is_some_and(|text| MEMORY.is_match(&text, true)),
        })
    }
}

/// Returns the text below a heading, up to the next `## ` heading.
fn section(report: &[&str], is_heading: impl Fn(&str) -> bool) -> Option<String> {
    let start = report.iter().position(|line| is_heading(line))? + 1;
    let end = report[start..]
        .iter()
        .position(|line| line.starts_with("## "))
        .map_or(report.len(), |len| start + len);
    Some(report[start..end].join("\n"))
}

/// Lists what is wrong with a report.
///
/// `role` is the template's name. `installed` holds the names of the `principle-*` cards that bmode bundles; when it is empty,
/// as in a copy without that folder, the principles are not checked. For the `claims-refuter` role, add the result of
/// [`refuter_problems`](crate::claims::refuter_problems).
///
/// Each problem is fixed text with words from the template or a `principle-*` name. It never repeats the report.
#[must_use]
pub fn check_report(
    role: &str,
    report: &str,
    spec: &ReportSpec,
    installed: &BTreeSet<String>,
) -> Vec<String> {
    let mut problems = Vec::new();
    let all = lines(report);
    for heading in &spec.headings {
        let title = strip(heading.split(',').next().unwrap_or_default());
        if title == "Summary" {
            match summary_block(&all) {
                Err(SummaryProblem::Missing) => {
                    problems.push(format!("missing heading: ## {heading}"));
                }
                Err(problem) => problems.push(problem.to_string()),
                Ok(block) if spec.wants_memory => {
                    problems.extend(memory_problem(&all[block.first..block.last].join("\n")));
                }
                Ok(_) => {}
            }
            continue;
        }
        let starts = |line: &str| {
            line.strip_prefix("## ")
                .is_some_and(|rest| rest.starts_with(title))
        };
        let Some(text) = section(&all, starts) else {
            problems.push(format!("missing heading: ## {heading}"));
            continue;
        };
        let numbered = title
            .split_once(". ")
            .filter(|(number, _)| !number.is_empty() && number.bytes().all(|b| b.is_ascii_digit()));
        if numbered.map_or(title, |(_, name)| name) == "Principles" && !installed.is_empty() {
            problems.extend(principle_problems(&text, title, installed));
        }
    }
    let prefix = format!("**{}:**", spec.label);
    let value = all
        .iter()
        .filter_map(|line| line.strip_prefix(prefix.as_str()).map(strip))
        .find(|value| !value.is_empty());
    match value {
        None => problems.push(format!("no {prefix} line")),
        Some(value) if !spec.values.iter().any(|allowed| allowed == value) => {
            problems.push(format!(
                "{} is not one of {}",
                spec.label,
                spec.values.join(", ")
            ));
        }
        Some(_) => {}
    }
    if role == "docs-review-refuter" {
        problems.extend(docs_verdict_problems(report));
    }
    let needs_place = match role {
        // A reviewer names what was checked also when nothing was found, so a PASS can't be empty.
        "scout" | "reviewer" => true,
        "implementor" => value == Some("DONE"),
        "gen-issue-decider" => value == Some("COMPLETE"),
        // The finder's places are in its findings file, and the refuter's are checked above.
        _ => false,
    };
    if needs_place && !PLACE.is_match(report, false) {
        problems.push("no path:line place anywhere in the report".to_owned());
    }
    problems
}

fn principle_problems(text: &str, title: &str, installed: &BTreeSet<String>) -> Vec<String> {
    let mut seen = BTreeSet::new();
    SLUG.spans(text)
        .unwrap_or_default()
        .into_iter()
        .map(|span| &text[span])
        .filter(|slug| seen.insert(*slug) && !installed.contains(*slug))
        .map(|slug| {
            format!("## {title}: unknown principle {slug}, bmode has no such principle card")
        })
        .collect()
}

fn memory_problem(summary: &str) -> Option<String> {
    let line = MEMORY
        .groups(summary)
        .and_then(|groups| groups.get(1).copied().flatten());
    let value = strip(line.unwrap_or_default());
    let value = value
        .strip_prefix('`')
        .and_then(|value| value.strip_suffix('`'))
        .unwrap_or(value);
    if MEMORY_VALUE.is_match(value, false) && !MEMORY_UNFILLED.is_match(value, true) {
        return None;
    }
    let what = if line.is_none() {
        "no **Memory:** line in ## Summary"
    } else {
        "the **Memory:** line in ## Summary has no valid answer"
    };
    Some(format!(
        "{what}; write one line: searched \"<query>\" in <project>: <ids used, or no match>, or tools unavailable, or \
         search failed: <reason>"
    ))
}

/// Returns the content of the first `json` code block.
pub(crate) fn json_block(report: &str) -> Option<&str> {
    let start = report.find("```json\n")? + "```json\n".len();
    let end = report[start..].find("\n```")?;
    Some(&report[start..start + end])
}

/// Lists what is wrong with the verdict list of a docs-review refuter.
fn docs_verdict_problems(report: &str) -> Vec<String> {
    let entries = match json_block(report).map(serde_json::from_str::<Value>) {
        Some(Ok(Value::Array(entries))) => entries,
        Some(Err(_)) => return vec!["the verdict list isn't JSON".to_owned()],
        Some(Ok(_)) | None => return vec!["no ```json verdict list".to_owned()],
    };
    let mut problems = Vec::new();
    for (n, entry) in entries.iter().enumerate() {
        let index = entry.get("index").and_then(Value::as_u64);
        let problem = if index != u64::try_from(n).ok() {
            format!("entry {n}: index isn't {n}")
        } else if !matches!(
            entry.get("verdict").and_then(Value::as_str),
            Some("upheld" | "refuted")
        ) {
            format!("entry {n}: verdict isn't upheld or refuted")
        } else if !entry
            .get("evidence")
            .is_some_and(|evidence| PLACE.is_match(&evidence.to_string(), false))
        {
            format!("entry {n}: evidence names no path:line")
        } else {
            continue;
        };
        problems.push(problem);
    }
    problems
}
