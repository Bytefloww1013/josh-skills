//! The JSON files that an audit keeps in its folder.

use std::collections::BTreeMap;
use std::path::Path;

use serde_json::{Map, Value, json};

use super::Refusal;
use crate::context::read_file;

/// Why a state file can't be used, such as `missing`. It follows the file's name in a message.
pub(super) type Reason = &'static str;

/// Reads a state file, and checks it with `parse`.
pub(super) fn load<T>(
    path: &Path,
    parse: impl FnOnce(&Map<String, Value>) -> Result<T, Reason>,
) -> Result<T, Reason> {
    let Ok(meta) = path.symlink_metadata() else {
        return Err("missing");
    };
    if meta.is_symlink() {
        return Err("must not be a symlink");
    }
    if !meta.is_file() {
        return Err("must be a regular file");
    }
    let value = read_file(path)
        .ok()
        .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .ok_or("invalid JSON")?;
    parse(value.as_object().ok_or("must be an object")?)
}

/// Reads a state file that the run can't go on without.
pub(super) fn require<T>(
    folder: &Path,
    name: &str,
    parse: impl FnOnce(&Map<String, Value>) -> Result<T, Reason>,
) -> Result<T, Refusal> {
    load(&folder.join(name), parse).map_err(|reason| Refusal(format!("{name} {reason}")))
}

type Fields = Map<String, Value>;

pub(super) fn text(fields: &Fields, key: &str) -> Option<String> {
    fields.get(key)?.as_str().map(str::to_owned)
}

/// Returns an empty text for an absent field, and `None` for a field of another type.
pub(super) fn optional_text(fields: &Fields, key: &str) -> Option<String> {
    match fields.get(key) {
        None => Some(String::new()),
        Some(value) => value.as_str().map(str::to_owned),
    }
}

/// Returns `false` for an absent field, and `None` for a field of another type.
pub(super) fn optional_flag(fields: &Fields, key: &str) -> Option<bool> {
    fields.get(key).map_or(Some(false), Value::as_bool)
}

fn flag(fields: &Fields, key: &str) -> Option<bool> {
    fields.get(key)?.as_bool()
}

fn texts(fields: &Fields, key: &str) -> Option<Vec<String>> {
    let items = fields.get(key)?.as_array()?;
    items.iter().map(|i| Some(i.as_str()?.to_owned())).collect()
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub(super) enum Severity {
    High,
    Medium,
    Low,
    #[default]
    Info,
}

impl Severity {
    pub(super) const ALL: [Self; 4] = [Self::High, Self::Medium, Self::Low, Self::Info];

    pub(super) const fn name(self) -> &'static str {
        match self {
            Self::High => "High",
            Self::Medium => "Medium",
            Self::Low => "Low",
            Self::Info => "Info",
        }
    }

    pub(super) fn parse(fields: &Fields) -> Option<Self> {
        let name = fields.get("severity")?.as_str()?;
        Self::ALL.into_iter().find(|known| known.name() == name)
    }
}

/// A finding of any kind of evidence. A field that does not apply is empty.
#[derive(Clone, Debug, Default)]
pub(super) struct Finding {
    pub(super) id: String,
    /// `static`, `test` or `judgment`.
    pub(super) evidence: &'static str,
    pub(super) kind: String,
    pub(super) severity: Severity,
    pub(super) confidence: String,
    pub(super) path: String,
    pub(super) line: i64,
    pub(super) quote: String,
    pub(super) problem: String,
    pub(super) proposed: String,
    /// `unreferenced`, `candidate`, `removed`, `keep`, or empty for a finding that removes nothing.
    pub(super) removal_label: String,
    /// `file`, `section` or empty.
    pub(super) removal_scope: String,
    /// The evidence, or for a judgment finding the refuter's verdict.
    pub(super) status: String,
    /// The path of the removal patch in the audit's folder.
    pub(super) patch: String,
    /// Where the refuter looked, and what it found there.
    pub(super) refuter: Option<(String, String)>,
    pub(super) keep_reason: String,
}

impl Finding {
    /// Writes a finding of the static checks for `static.json`.
    pub(super) fn static_json(&self) -> Value {
        json!({
            "evidence": "static",
            "kind": self.kind,
            "severity": self.severity.name(),
            "path": self.path,
            "line": self.line,
            "quote": self.quote,
            "problem": self.problem,
            "proposed": self.proposed,
            "removal_label": self.removal_label,
        })
    }

    pub(super) fn json(&self) -> Value {
        let mut value = json!({
            "id": self.id,
            "evidence": self.evidence,
            "kind": self.kind,
            "severity": self.severity.name(),
            "confidence": self.confidence,
            "path": self.path,
            "line": self.line,
            "quote": self.quote,
            "problem": self.problem,
            "proposed": self.proposed,
            "removal_label": self.removal_label,
            "removal_scope": self.removal_scope,
            "status": self.status,
            "patch": self.patch,
        });
        if let Some((place, evidence)) = &self.refuter {
            value["refuter_where"] = place.as_str().into();
            value["refuter_evidence"] = evidence.as_str().into();
        }
        if !self.keep_reason.is_empty() {
            value["keep_reason"] = self.keep_reason.as_str().into();
        }
        value
    }

    fn from_static(value: &Value) -> Option<Self> {
        let fields = value.as_object()?;
        Some(Self {
            evidence: "static",
            status: "static".into(),
            confidence: "high".into(),
            severity: Severity::parse(fields)?,
            kind: text(fields, "kind")?,
            path: text(fields, "path")?,
            problem: text(fields, "problem")?,
            line: fields.get("line")?.as_i64()?,
            quote: optional_text(fields, "quote")?,
            proposed: optional_text(fields, "proposed")?,
            removal_label: optional_text(fields, "removal_label")?,
            ..Self::default()
        })
    }

    /// Reads the fields of `findings.json` that `apply` and `settle` use.
    fn from_report(value: &Value) -> Option<Self> {
        let fields = value.as_object()?;
        let evidence = text(fields, "evidence")?;
        Some(Self {
            id: text(fields, "id").filter(|id| !id.is_empty())?,
            // Text that is no known evidence counts as a judgment, which needs an upheld verdict to be applied.
            evidence: ["static", "test"]
                .into_iter()
                .find(|known| *known == evidence)
                .unwrap_or("judgment"),
            kind: text(fields, "kind")?,
            path: text(fields, "path")?,
            status: text(fields, "status")?,
            removal_label: text(fields, "removal_label")?,
            line: fields.get("line")?.as_i64().filter(|line| *line >= 1)?,
            quote: optional_text(fields, "quote")?,
            proposed: optional_text(fields, "proposed")?,
            removal_scope: optional_text(fields, "removal_scope")?,
            patch: optional_text(fields, "patch")?,
            ..Self::default()
        })
    }

    pub(super) fn has_proposal(&self) -> bool {
        let text = self.proposed.trim();
        !text.is_empty() && !text.starts_with("None:")
    }

    pub(super) fn removes_file(&self) -> bool {
        self.kind == "unreferenced file"
            || (self.removal_label == "candidate" && self.removal_scope == "file")
    }

    /// Reports a finding that can be approved.
    pub(super) fn is_actionable(&self) -> bool {
        let settled = match self.evidence {
            "judgment" => self.status == "upheld",
            "test" => false,
            _ => !matches!(self.status.as_str(), "test" | "refuted" | "unverified"),
        };
        settled && (self.has_proposal() || self.removes_file())
    }
}

fn findings_with(
    fields: &Fields,
    read: fn(&Value) -> Option<Finding>,
) -> Result<Vec<Finding>, Reason> {
    fields
        .get("findings")
        .and_then(|items| items.as_array()?.iter().map(read).collect())
        .ok_or("findings invalid")
}

pub(super) fn report_findings(fields: &Fields) -> Result<Vec<Finding>, Reason> {
    findings_with(fields, Finding::from_report)
}

/// The content of `static.json`.
#[derive(Debug)]
pub(super) struct Static {
    pub(super) total_skills: i64,
    pub(super) description_chars: i64,
    /// The part of `description_chars` that hosts load for the model to choose from.
    pub(super) model_invocable_chars: i64,
    pub(super) findings: Vec<Finding>,
}

impl Static {
    pub(super) fn json(&self) -> Value {
        json!({
            "total_skills": self.total_skills,
            "total_description_chars": self.description_chars,
            "model_invocable_description_chars": self.model_invocable_chars,
            "findings": self.findings.iter().map(Finding::static_json).collect::<Vec<_>>(),
        })
    }

    pub(super) fn parse(fields: &Fields) -> Result<Self, Reason> {
        let total = |key: &str| {
            fields
                .get(key)
                .and_then(Value::as_i64)
                .ok_or("totals invalid")
        };
        Ok(Self {
            total_skills: total("total_skills")?,
            description_chars: total("total_description_chars")?,
            model_invocable_chars: total("model_invocable_description_chars")?,
            findings: findings_with(fields, Finding::from_static)?,
        })
    }
}

/// A Markdown file that a reviewer reads, with its number of lines.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(super) struct Assigned {
    pub(super) path: String,
    pub(super) lines: i64,
}

/// The eval cases that reach the target.
#[derive(Clone, Debug, Default)]
pub(super) struct Coverage {
    pub(super) reachable: bool,
    pub(super) weak: bool,
    pub(super) cases: Vec<String>,
    pub(super) note: String,
    pub(super) model: String,
    pub(super) attempts: i64,
    pub(super) cap_usd: f64,
    pub(super) worst_case_usd: f64,
}

impl Coverage {
    fn parse(value: Option<&Value>) -> Result<Self, Reason> {
        let fields = value.and_then(Value::as_object);
        let head = fields.and_then(|f| Some((f, flag(f, "reachable")?, text(f, "note")?)));
        let (fields, reachable, note) = head.ok_or("eval coverage invalid")?;
        if !reachable {
            return Ok(Self {
                note,
                ..Self::default()
            });
        }
        let number = |key: &str| fields.get(key).and_then(Value::as_f64);
        (|| {
            Some(Self {
                reachable,
                note,
                weak: optional_flag(fields, "weak")?,
                cases: texts(fields, "cases")?,
                model: text(fields, "model")?,
                attempts: fields.get("attempts")?.as_i64()?,
                cap_usd: number("cap_usd")?,
                worst_case_usd: number("worst_case_usd")?,
            })
        })()
        .ok_or("eval coverage fields invalid")
    }

    fn json(&self) -> Value {
        json!({
            "reachable": self.reachable,
            "weak": self.weak,
            "cases": self.cases,
            "note": self.note,
            "model": self.model,
            "attempts": self.attempts,
            "cap_usd": self.cap_usd,
            "worst_case_usd": self.worst_case_usd,
        })
    }
}

/// The content of `plan.json`.
#[derive(Debug)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "each one is a separate field of plan.json"
)]
pub(super) struct Plan {
    /// Whether the plugin is in its source checkout. An installed copy is read-only.
    pub(super) is_source: bool,
    pub(super) version: String,
    pub(super) head: String,
    pub(super) cleanliness: String,
    pub(super) full: bool,
    pub(super) target: String,
    pub(super) playbook: String,
    pub(super) paid: bool,
    pub(super) approve: bool,
    pub(super) groups: Vec<Vec<Assigned>>,
    pub(super) coverage: Coverage,
}

impl Plan {
    pub(super) const fn mode(&self) -> &'static str {
        if self.is_source {
            "source"
        } else {
            "installed"
        }
    }

    /// Returns the target as the user writes it.
    pub(super) fn shown_target(&self) -> String {
        if self.full {
            "--full".into()
        } else if self.playbook.is_empty() {
            self.target.clone()
        } else {
            format!("{} {}", self.target, self.playbook)
        }
    }

    pub(super) fn json(&self) -> Value {
        let group = |files: &Vec<Assigned>| -> Value {
            files
                .iter()
                .map(|file| json!({"path": file.path, "lines": file.lines}))
                .collect()
        };
        json!({
            "mode": self.mode(),
            "version": self.version,
            "head": self.head,
            "cleanliness": self.cleanliness,
            "full": self.full,
            "target": self.target,
            "playbook": self.playbook,
            "paid": self.paid,
            "approve": self.approve,
            "groups": self.groups.iter().map(group).collect::<Value>(),
            "eval_coverage": self.coverage.json(),
        })
    }

    pub(super) fn parse(fields: &Fields) -> Result<Self, Reason> {
        let is_source = match fields.get("mode").and_then(Value::as_str) {
            Some("source") => true,
            Some("installed") => false,
            _ => return Err("mode invalid"),
        };
        let assigned = |item: &Value| {
            let fields = item.as_object()?;
            Some(Assigned {
                path: text(fields, "path")?,
                lines: fields.get("lines")?.as_i64()?,
            })
        };
        let plan = (|| {
            Some(Self {
                is_source,
                version: text(fields, "version")?,
                target: text(fields, "target")?,
                full: flag(fields, "full")?,
                playbook: optional_text(fields, "playbook")?,
                head: optional_text(fields, "head")?,
                cleanliness: optional_text(fields, "cleanliness")?,
                paid: optional_flag(fields, "paid")?,
                approve: optional_flag(fields, "approve")?,
                groups: Vec::new(),
                coverage: Coverage::default(),
            })
        })()
        .ok_or("fields invalid")?;
        let groups = fields.get("groups").and_then(|groups| {
            let group = |files: &Value| files.as_array()?.iter().map(assigned).collect();
            groups.as_array()?.iter().map(group).collect()
        });
        Ok(Self {
            groups: groups.ok_or("groups invalid")?,
            coverage: Coverage::parse(fields.get("eval_coverage"))?,
            ..plan
        })
    }
}

/// How far the approved removals are.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(super) enum Phase {
    /// The files are deleted, and the tests did not run yet.
    #[default]
    Applied,
    /// The tests were compared, and the removals are kept or reverted.
    Settled,
    /// The plugin could not be put back to `HEAD`. `settle` tries it again.
    RevertFailed,
}

impl Phase {
    const ALL: [Self; 3] = [Self::Applied, Self::Settled, Self::RevertFailed];

    const fn name(self) -> &'static str {
        match self {
            Self::Applied => "applied",
            Self::Settled => "settled",
            Self::RevertFailed => "revert_failed",
        }
    }
}

/// What became of one approved finding.
#[derive(Clone, Debug, Default)]
pub(super) struct Verdict {
    pub(super) label: String,
    pub(super) reason: String,
}

/// The content of `apply.json`.
#[derive(Clone, Debug, Default)]
#[expect(
    clippy::struct_field_names,
    reason = "the names are the keys of apply.json"
)]
pub(super) struct Applied {
    pub(super) phase: Phase,
    /// The commit that the removals were applied on.
    pub(super) head: String,
    /// The patch or path of each removal that was applied.
    pub(super) applied: Vec<String>,
    pub(super) applied_ids: Vec<String>,
    pub(super) failed_ids: Vec<String>,
    /// The paths that `apply` deleted, relative to the plugin.
    pub(super) patch_paths: Vec<String>,
    /// The other paths that changed before `settle`.
    pub(super) refactor_paths: Vec<String>,
    pub(super) reverted: bool,
    pub(super) revert_failed: bool,
    pub(super) residual_paths: Vec<String>,
    pub(super) reason: String,
    pub(super) newly_failed: Vec<String>,
    pub(super) tests_could_not_run: bool,
    /// The verdict of each finding, by ID.
    pub(super) outcomes: BTreeMap<String, Verdict>,
}

impl Applied {
    pub(super) fn json(&self) -> Value {
        let outcomes: Map<String, Value> = self
            .outcomes
            .iter()
            .map(|(id, verdict)| {
                let value = json!({"label": verdict.label, "reason": verdict.reason});
                (id.clone(), value)
            })
            .collect();
        json!({
            "phase": self.phase.name(),
            "head": self.head,
            "applied": self.applied,
            "applied_ids": self.applied_ids,
            "failed_ids": self.failed_ids,
            "patch_paths": self.patch_paths,
            "refactor_paths": self.refactor_paths,
            "reverted": self.reverted,
            "revert_failed": self.revert_failed,
            "residual_paths": self.residual_paths,
            "reason": self.reason,
            "newly_failed": self.newly_failed,
            "tests_could_not_run": self.tests_could_not_run,
            "outcomes": outcomes,
        })
    }

    pub(super) fn parse(fields: &Fields) -> Result<Self, Reason> {
        let name = fields.get("phase").and_then(Value::as_str);
        let phase = Phase::ALL
            .into_iter()
            .find(|phase| name == Some(phase.name()))
            .ok_or("phase invalid")?;
        let state = (|| {
            Some(Self {
                phase,
                head: text(fields, "head").filter(|head| !head.is_empty())?,
                reason: text(fields, "reason")?,
                reverted: flag(fields, "reverted")?,
                revert_failed: flag(fields, "revert_failed")?,
                applied: texts(fields, "applied")?,
                applied_ids: texts(fields, "applied_ids")?,
                failed_ids: texts(fields, "failed_ids")?,
                patch_paths: texts(fields, "patch_paths")?,
                refactor_paths: texts(fields, "refactor_paths")?,
                residual_paths: texts(fields, "residual_paths")?,
                newly_failed: texts(fields, "newly_failed")?,
                tests_could_not_run: optional_flag(fields, "tests_could_not_run")?,
                outcomes: BTreeMap::new(),
            })
        })()
        .ok_or("fields invalid")?;
        let verdict = |(id, value): (&String, &Value)| {
            let fields = value.as_object()?;
            let verdict = Verdict {
                label: optional_text(fields, "label")?,
                reason: optional_text(fields, "reason")?,
            };
            Some((id.clone(), verdict))
        };
        let outcomes = fields
            .get("outcomes")
            .and_then(|all| all.as_object()?.iter().map(verdict).collect());
        Ok(Self {
            outcomes: outcomes.ok_or("outcomes invalid")?,
            ..state
        })
    }
}
