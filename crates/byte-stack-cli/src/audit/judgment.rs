//! The findings of the reviewers, and the verdicts of the refuter on them.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

use byte_stack_core::fs_safe::checked;
use byte_stack_core::rx::strip;
use serde_json::{Map, Value};

use super::state::{Finding, Reason, Severity, load, optional_flag, optional_text, text};
use super::{is_plain_file, plain_parts};

const KINDS: [&str; 6] = [
    "contradiction",
    "broken flow",
    "unsatisfiable instruction",
    "undefined term",
    "wasted work",
    "unused content",
];
/// The confidence levels, the best first.
const CONFIDENCES: [&str; 3] = ["high", "medium", "low"];
const STATUSES: [&str; 2] = ["COMPLETE", "GAPS"];

/// The fewest characters of a quote, without white space. A shorter one is on too many lines to prove anything.
const MIN_QUOTE: usize = 6;

/// What one reviewer delivered.
#[derive(Debug)]
pub(super) struct Group {
    pub(super) number: usize,
    /// `COMPLETE`, `GAPS`, or `not run` for a findings file that can't be used.
    pub(super) status: String,
    /// Whether the coordinator did the review itself.
    pub(super) inline: bool,
    pub(super) reason: String,
}

impl Group {
    pub(super) fn json(&self) -> Value {
        serde_json::json!({
            "group": self.number,
            "status": self.status,
            "inline": self.inline,
            "reason": self.reason,
        })
    }
}

type Fields = Map<String, Value>;

/// Reads `status` when it is one that a reviewer or refuter can report.
fn status(fields: &Fields) -> Option<String> {
    text(fields, "status").filter(|status| STATUSES.contains(&status.as_str()))
}

/// Returns the text of a field that has to say something.
fn filled(fields: &Fields, key: &str) -> Option<String> {
    text(fields, key).filter(|text| !strip(text).is_empty())
}

/// Reads the findings file of a group.
pub(super) fn read_group(folder: &Path, number: usize) -> (Group, Vec<Finding>) {
    let snapshot = folder.join("plugin");
    let path = folder.join(format!("findings-{number}.json"));
    let mut reason = String::new();
    let read = load(&path, |fields| Ok(fields.clone()))
        .map_err(|fault| format!("findings file {fault}"))
        .and_then(|fields| parse_group(&fields, number, &snapshot).map_err(str::to_owned));
    let (status, inline, findings) = read.unwrap_or_else(|fault| {
        reason = fault;
        ("not run".to_owned(), false, Vec::new())
    });
    let group = Group {
        number,
        status,
        inline,
        reason,
    };
    (group, findings)
}

fn parse_group(
    fields: &Fields,
    number: usize,
    snapshot: &Path,
) -> Result<(String, bool, Vec<Finding>), Reason> {
    let status = status(fields).ok_or("findings status invalid")?;
    let inline = optional_flag(fields, "inline").ok_or("findings inline flag invalid")?;
    let is_other = |group: &Value| group.as_u64() != u64::try_from(number).ok();
    if fields.get("group").is_some_and(is_other) {
        return Err("findings group mismatch");
    }
    let items = fields.get("findings").and_then(Value::as_array);
    let findings = items
        .ok_or("findings list missing")?
        .iter()
        .map(|item| parse_finding(item, snapshot))
        .collect::<Result<_, _>>()?;
    Ok((status, inline, findings))
}

fn parse_finding(item: &Value, snapshot: &Path) -> Result<Finding, Reason> {
    let fields = item.as_object().ok_or("finding entry must be an object")?;
    let known = |key: &str, values: &[&str]| {
        text(fields, key)
            .filter(|value| values.contains(&value.as_str()))
            .ok_or("finding enum invalid")
    };
    let kind = known("kind", &KINDS)?;
    let severity = Severity::parse(fields).ok_or("finding enum invalid")?;
    let confidence = known("confidence", &CONFIDENCES)?;
    let path = text(fields, "path")
        .filter(|path| {
            plain_parts(path)
                .and_then(|parts| checked(snapshot, &parts).ok())
                .is_some_and(|path| is_plain_file(&path))
        })
        .ok_or("finding path invalid")?;
    let line = fields
        .get("line")
        .and_then(Value::as_i64)
        .filter(|line| *line >= 1)
        .ok_or("finding line invalid")?;
    let quote = filled(fields, "quote").ok_or("finding quote missing")?;
    let claim = filled(fields, "claim").ok_or("finding claim missing")?;
    let proposed = optional_text(fields, "proposed").ok_or("finding proposed field invalid")?;
    let is_candidate = optional_flag(fields, "removal_candidate")
        .ok_or("finding removal_candidate flag invalid")?;
    let removal_scope = optional_text(fields, "removal_scope")
        .filter(|scope| matches!(scope.as_str(), "" | "file" | "section"))
        .ok_or("finding removal_scope invalid")?;
    // A quote that is not in the snapshot proves nothing, so such a finding never reaches the refuter or the approval.
    let is_proven = has_quote(snapshot, &path, line, &quote);
    Ok(Finding {
        id: String::new(),
        evidence: "judgment",
        kind,
        severity,
        confidence,
        path,
        line,
        quote,
        problem: strip(&claim).to_owned(),
        proposed: strip(&proposed).to_owned(),
        removal_label: if is_proven && is_candidate {
            "candidate".to_owned()
        } else {
            String::new()
        },
        removal_scope,
        status: if is_proven { "not run" } else { "unverified" }.to_owned(),
        ..Finding::default()
    })
}

/// Reports whether a file of the snapshot has exactly this quote starting on this line.
pub(super) fn has_quote(snapshot: &Path, path: &str, line: i64, quote: &str) -> bool {
    let visible = quote
        .chars()
        .filter(|ch| !byte_stack_core::rx::is_space(*ch));
    if visible.count() < MIN_QUOTE {
        return false;
    }
    let file = plain_parts(path).and_then(|parts| checked(snapshot, &parts).ok());
    let text = file.and_then(|file| String::from_utf8(fs::read(file).ok()?).ok());
    let Some(text) = text.filter(|text| !text.contains('\0')) else {
        return false;
    };
    let text = text.replace("\r\n", "\n");
    let quote = quote.replace("\r\n", "\n");
    let row = usize::try_from(line)
        .ok()
        .and_then(|line| line.checked_sub(1));
    let Some(row) = row.and_then(|row| text.split('\n').nth(row)) else {
        return false;
    };
    let start = row.as_ptr().addr() - text.as_ptr().addr();
    text[start..].find(&quote).is_some_and(|at| at < row.len())
}

/// Keeps the best finding for each place and kind, and numbers them.
///
/// A finding with a proven quote wins, whatever the severity of the other one is.
pub(super) fn merged(findings: Vec<Finding>) -> Vec<Finding> {
    let rank = |f: &Finding| {
        let confidence = CONFIDENCES.iter().position(|known| *known == f.confidence);
        (f.status == "unverified", f.severity, confidence)
    };
    let mut best: BTreeMap<(String, i64, String), Finding> = BTreeMap::new();
    for finding in findings {
        let key = (finding.path.clone(), finding.line, finding.kind.clone());
        if best
            .get(&key)
            .is_none_or(|kept| rank(&finding) < rank(kept))
        {
            best.insert(key, finding);
        }
    }
    // The map is in the order of path, line and kind, and the sort keeps it for findings of one severity.
    let mut kept: Vec<Finding> = best.into_values().collect();
    kept.sort_by_key(|finding| finding.severity);
    for (finding, number) in kept.iter_mut().zip(1..) {
        finding.id = format!("J-{number:02}");
    }
    kept
}

/// What the refuter delivered.
#[derive(Debug)]
pub(super) enum Refuted {
    /// There is no proven judgment finding.
    NotNeeded,
    NotRun,
    Invalid(String),
    Done {
        status: String,
        inline: bool,
    },
}

impl Refuted {
    pub(super) fn status(&self) -> &str {
        match self {
            Self::NotNeeded => "not needed",
            Self::NotRun => "not run",
            Self::Invalid(_) => "invalid",
            Self::Done { status, .. } => status,
        }
    }

    pub(super) const fn is_inline(&self) -> bool {
        matches!(self, Self::Done { inline: true, .. })
    }

    pub(super) fn reason(&self) -> &str {
        match self {
            Self::Invalid(reason) => reason,
            Self::NotNeeded | Self::NotRun | Self::Done { .. } => "",
        }
    }
}

struct Verdict {
    is_upheld: bool,
    place: String,
    evidence: String,
}

/// Reads the refuter's file, and puts its verdicts on the proven findings.
pub(super) fn refute(folder: &Path, findings: &mut [Finding]) -> Refuted {
    let path = folder.join("refute.json");
    let ids: BTreeSet<&str> = findings
        .iter()
        .filter(|finding| finding.status != "unverified")
        .map(|finding| finding.id.as_str())
        .collect();
    let is_absent = path.symlink_metadata().is_err();
    if is_absent {
        return if ids.is_empty() {
            Refuted::NotNeeded
        } else {
            Refuted::NotRun
        };
    }
    let fields = match load(&path, |fields| Ok(fields.clone())) {
        Ok(fields) => fields,
        Err(reason) => return Refuted::Invalid(format!("refute file {reason}")),
    };
    if ids.is_empty() {
        return Refuted::NotNeeded;
    }
    let (status, inline, mut verdicts) = match parse_verdicts(&fields, &ids) {
        Ok(read) => read,
        Err(reason) => return Refuted::Invalid(reason.to_owned()),
    };
    for finding in findings {
        let Some(verdict) = verdicts.remove(&finding.id) else {
            continue;
        };
        if verdict.is_upheld {
            "upheld".clone_into(&mut finding.status);
        } else {
            "refuted".clone_into(&mut finding.status);
            finding.removal_label = String::new();
        }
        finding.refuter = Some((verdict.place, verdict.evidence));
    }
    Refuted::Done { status, inline }
}

type Verdicts = (String, bool, BTreeMap<String, Verdict>);

fn parse_verdicts(fields: &Fields, ids: &BTreeSet<&str>) -> Result<Verdicts, Reason> {
    const SCHEMA: Reason = "refute schema invalid";
    let status = status(fields).ok_or(SCHEMA)?;
    let inline = optional_flag(fields, "inline").ok_or(SCHEMA)?;
    let items = fields.get("verdicts").and_then(Value::as_array);
    let mut verdicts = BTreeMap::new();
    for item in items.ok_or(SCHEMA)? {
        let fields = item.as_object().ok_or("refute verdict must be an object")?;
        let read = || {
            let verdict = Verdict {
                is_upheld: match fields.get("verdict")?.as_str()? {
                    "upheld" => true,
                    "refuted" => false,
                    _ => return None,
                },
                place: strip(&filled(fields, "where")?).to_owned(),
                evidence: strip(&filled(fields, "evidence")?).to_owned(),
            };
            Some((text(fields, "id").filter(|id| !id.is_empty())?, verdict))
        };
        let (id, verdict) = read().ok_or("refute verdict fields invalid")?;
        if verdicts.insert(id, verdict).is_some() {
            return Err("duplicate verdict id");
        }
    }
    if !verdicts.keys().map(String::as_str).eq(ids.iter().copied()) {
        return Err("missing or extra verdict id");
    }
    Ok((status, inline, verdicts))
}
