//! Plans the approved candidates, then writes the ones that nothing stands against.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::ErrorKind;
use std::path::Path;

use byte_stack_core::assets::{
    Kind, SCHEMA_VERSION, Source, WriteStatus, inspect_file, resolve, unified_diff, validate_key,
    validate_playbook_text,
};
use byte_stack_core::fs_safe::{AssetWrite, check_regular, checked, sha256_hex, write_asset};
use byte_stack_core::rx::unix_line_ends;
use byte_stack_core::safety::{Emit, FixedError};
use serde_json::{Map, Value, json};

use super::Worktree;
use super::candidates::{Body, Candidate, check, label};
use super::dedupe::{Existing, Sources, Verdict};
use crate::args::Args;
use crate::capture::{CaptureError, Captured, Mode, capture};
use crate::context::{Context, read_file, read_text, reason};
use crate::outcome::Outcome;

const ROOT: &str = ".byte-stack";

/// The candidates that each option names.
struct Allowed<'a> {
    approve: BTreeSet<&'a str>,
    update: BTreeSet<&'a str>,
    force: BTreeSet<&'a str>,
    override_bundled: BTreeSet<&'a str>,
    duplicate: BTreeSet<&'a str>,
}

impl<'a> Allowed<'a> {
    fn new(args: &'a Args) -> Self {
        let ids = |name| args.all(name).collect();
        Self {
            approve: ids("--approve"),
            update: ids("--update"),
            force: ids("--force"),
            override_bundled: ids("--override-bundled"),
            duplicate: ids("--allow-duplicate"),
        }
    }

    /// Reports the ids that no candidate has.
    fn unknown(&self, data: &Value) -> Vec<String> {
        let candidates = data.get("candidates").and_then(Value::as_array);
        let known: BTreeSet<&str> = candidates
            .into_iter()
            .flatten()
            .filter_map(|item| item.get("id")?.as_str())
            .collect();
        [
            ("--approve", &self.approve),
            ("--update", &self.update),
            ("--force", &self.force),
            ("--override-bundled", &self.override_bundled),
            ("--allow-duplicate", &self.duplicate),
        ]
        .into_iter()
        .filter_map(|(flag, ids)| {
            let unknown: Vec<String> = ids.difference(&known).map(|id| label(id)).collect();
            let names = unknown.join(", ");
            (!unknown.is_empty()).then(|| format!("unknown candidate ID(s) in {flag}: {names}"))
        })
        .collect()
    }

    fn mode(&self, id: &str, dry_run: bool) -> Mode {
        Mode {
            dry_run,
            update: self.update.contains(id),
            force: self.force.contains(id),
        }
    }

    /// Returns why a candidate must not be written, or `None` when the options allow it.
    fn refusal(&self, id: &str, flags: &[&str]) -> Option<String> {
        let duplicate = self.duplicate.contains(id);
        let mut parts = Vec::new();
        if flags.contains(&"restates-steering") && !duplicate {
            parts.push(format!(
                "candidate restates steering files; pass --allow-duplicate {id} to write anyway"
            ));
        }
        if flags.contains(&"duplicates-catalog") && !duplicate {
            parts.push(format!("candidate duplicates an existing catalog entry; pass --allow-duplicate {id} to write anyway"));
        }
        if flags.contains(&"overrides-bundled") && !self.override_bundled.contains(id) {
            parts.push(format!("candidate overrides bundled byte-stack asset; pass --override-bundled {id} to write anyway"));
        }
        (!parts.is_empty()).then(|| parts.join("; "))
    }
}

/// What happens to one candidate.
struct Plan<'a> {
    candidate: &'a Candidate,
    relative: String,
    status: WriteStatus,
    reason: String,
    diff: String,
    verdict: Verdict,
    /// What the target held when the plan was made.
    existing: Option<Vec<u8>>,
    is_written: bool,
}

/// Why the command stops.
enum Fault {
    /// The candidates break these rules.
    Invalid(Vec<String>),
    /// The place can't be used.
    Failed(FixedError),
}

impl From<FixedError> for Fault {
    fn from(error: FixedError) -> Self {
        Self::Failed(error)
    }
}

impl From<CaptureError> for Fault {
    fn from(error: CaptureError) -> Self {
        match error {
            CaptureError::Invalid(problems) => {
                Self::Invalid(problems.iter().map(ToString::to_string).collect())
            }
            CaptureError::Failed(error) => Self::Failed(error),
        }
    }
}

pub(super) fn run(
    context: &Context,
    bmode: Option<&str>,
    args: &Args,
) -> Result<Outcome, FixedError> {
    let worktree = Worktree::find(context, bmode, args.value("--cwd"))?;
    let raw = match args.value("--candidates") {
        Some(path) => read_file(&context.path(path))?,
        None => context.stdin()?,
    };
    let command = Command {
        worktree: &worktree,
        allowed: Allowed::new(args),
        dry_run: args.has("--dry-run"),
        as_json: args.has("--json"),
    };
    match command.run(&raw) {
        Ok(outcome) => Ok(outcome),
        Err(Fault::Failed(error)) => Err(error),
        Err(Fault::Invalid(problems)) => Ok(command.invalid(&problems)),
    }
}

struct Command<'a> {
    worktree: &'a Worktree<'a>,
    allowed: Allowed<'a>,
    dry_run: bool,
    as_json: bool,
}

impl Command<'_> {
    fn invalid(&self, problems: &[String]) -> Outcome {
        if self.as_json {
            let report = json!({"errors": problems, "status": "invalid"});
            return Outcome::printed(self.worktree.emit(&report, Emit::Json)).with_code(1);
        }
        let lines: Vec<String> = problems
            .iter()
            .map(|problem| format!("candidate error: {problem}"))
            .collect();
        let text = self.worktree.emit(&lines.join("\n").into(), Emit::Text);
        Outcome::default().with_code(1).with_err(text)
    }

    fn run(&self, raw: &[u8]) -> Result<Outcome, Fault> {
        let data: Value = serde_json::from_slice(raw)
            .map_err(|_error| Fault::Invalid(vec!["invalid candidates JSON".to_owned()]))?;
        let checked = check(self.worktree, &data);
        let mut problems = checked.as_ref().err().cloned().unwrap_or_default();
        if !self.dry_run && self.allowed.approve.is_empty() {
            let message = "at least one --approve ID is required unless --dry-run is set";
            problems.push(message.to_owned());
        }
        problems.extend(self.allowed.unknown(&data));
        let mut candidates = checked.unwrap_or_default();
        if problems.is_empty() {
            let approved = &self.allowed.approve;
            let takes_all = self.dry_run && approved.is_empty();
            candidates.retain(|item| takes_all || approved.contains(item.id.as_str()));
            problems.extend(collisions(&candidates));
        }
        if !problems.is_empty() {
            return Err(Fault::Invalid(problems));
        }

        let mut sources = Sources::read(self.worktree)?;
        for candidate in &candidates {
            check_folders(&self.worktree.repo, candidate)?;
        }
        let mut plans = Vec::new();
        for candidate in &candidates {
            plans.push(self.plan(candidate, &mut sources)?);
        }
        if !self.dry_run {
            for plan in &mut plans {
                if plan.status.writes() {
                    self.write(plan)?;
                }
            }
        }
        Ok(self.report(&plans, &sources))
    }

    fn plan<'c>(&self, candidate: &'c Candidate, sources: &mut Sources) -> Result<Plan<'c>, Fault> {
        let (plan, sha256) = match &candidate.body {
            Body::Payload(payload) => (self.plan_capture(candidate, payload, sources)?, None),
            Body::Content { text, .. } => {
                let sha256 = sha256_hex(text.as_bytes());
                let plan = self.plan_content(candidate, text, &sha256, sources)?;
                (plan, Some(sha256))
            }
        };
        if plan.status.writes() {
            sources.add_planned(candidate, sha256);
        }
        Ok(plan)
    }

    fn capture(&self, id: &str, payload: &Value, dry_run: bool) -> Result<Captured, CaptureError> {
        let mode = self.allowed.mode(id, dry_run);
        capture(self.worktree.context, &self.worktree.repo, payload, mode)
    }

    fn plan_capture<'c>(
        &self,
        candidate: &'c Candidate,
        payload: &Value,
        sources: &Sources,
    ) -> Result<Plan<'c>, Fault> {
        let captured = self.capture(&candidate.id, payload, true)?;
        let existing = match captured.status {
            WriteStatus::Create => Existing::Nothing,
            WriteStatus::Unchanged => Existing::Same,
            _ => Existing::Other,
        };
        let verdict = sources.judge(candidate, existing, None);
        let mut status = captured.status;
        let mut reason = captured.reason.to_owned();
        if status != WriteStatus::Unchanged
            && let Some(refusal) = self.allowed.refusal(&candidate.id, &verdict.flags)
        {
            reason = if status == WriteStatus::Conflict {
                format!("{reason}; {refusal}")
            } else {
                refusal
            };
            status = WriteStatus::Conflict;
        }
        Ok(Plan {
            candidate,
            relative: captured.relative,
            status,
            reason,
            diff: captured.diff,
            verdict,
            existing: None,
            is_written: false,
        })
    }

    fn plan_content<'c>(
        &self,
        candidate: &'c Candidate,
        text: &str,
        sha256: &str,
        sources: &Sources,
    ) -> Result<Plan<'c>, Fault> {
        let Candidate { id, kind, key, .. } = candidate;
        let relative = format!("{ROOT}/{}/{key}", kind.as_str());
        let target = checked(&self.worktree.repo, &parts(candidate)?);
        let target = target.map_err(|error| reason(&error))?;
        check_regular(&target).map_err(|error| reason(&error))?;
        let existing = target.exists().then(|| read_file(&target)).transpose()?;
        let state = match &existing {
            None => Existing::Nothing,
            Some(old) if old == text.as_bytes() => Existing::Same,
            Some(_) => Existing::Other,
        };
        let mut verdict = sources.judge(candidate, state, Some(sha256));
        let refusal = self.allowed.refusal(id, &verdict.flags);
        let new = format!("b/{relative}");
        let (status, reason, diff) = match &existing {
            None => {
                let diff = unified_diff("", text, "/dev/null", &new);
                if let Some(refusal) = refusal {
                    (WriteStatus::Conflict, refusal, diff)
                } else {
                    let kind = kind.as_str().trim_end_matches('s');
                    (WriteStatus::Create, format!("new {kind}"), diff)
                }
            }
            Some(_) if state == Existing::Same => {
                let reason = "already up to date".to_owned();
                (WriteStatus::Unchanged, reason, String::new())
            }
            Some(old) => {
                let old = unix_line_ends(String::from_utf8_lossy(old).into_owned());
                let mut diff = unified_diff(&old, text, &format!("a/{relative}"), &new);
                let mut note = "";
                if old == text {
                    note = " (line endings differ)";
                    diff = format!(
                        "--- a/{relative}\n+++ {new}\n@@ line endings differ (existing file uses CR/CRLF; candidate uses LF) @@\n"
                    );
                    let differs = format!("differs{note}");
                    verdict.reason = verdict.reason.replacen("differs", &differs, 1);
                }
                let guard = (!self.allowed.force.contains(id.as_str())).then(|| {
                    format!("refusing to overwrite differing {relative}{note} without --force {id}")
                });
                let refusals: Vec<String> = guard.into_iter().chain(refusal).collect();
                if refusals.is_empty() {
                    let reason = format!("forced overwrite of existing {relative}{note}");
                    (WriteStatus::ForceOverwrite, reason, diff)
                } else {
                    (WriteStatus::Conflict, refusals.join("; "), diff)
                }
            }
        };
        Ok(Plan {
            candidate,
            relative,
            status,
            reason,
            diff,
            verdict,
            existing,
            is_written: false,
        })
    }

    /// Writes one planned candidate, and changes the plan to what happened.
    fn write(&self, plan: &mut Plan<'_>) -> Result<(), Fault> {
        let Candidate {
            id,
            kind,
            key,
            body,
            ..
        } = plan.candidate;
        match body {
            Body::Payload(payload) => {
                let captured = self.capture(id, payload, false)?;
                plan.status = captured.status;
                captured.reason.clone_into(&mut plan.reason);
                plan.diff = captured.diff;
                if plan.status == WriteStatus::Conflict {
                    return Ok(());
                }
                let text = read_text(&captured.path)?;
                if !validate_playbook_text(&text, Some(*kind), Some(key)).is_empty() {
                    return Err(FixedError::new("post-write validation failed").into());
                }
            }
            Body::Content {
                text,
                is_executable,
            } => self.write_content(plan, text, *is_executable)?,
        }
        if plan.status == WriteStatus::Conflict {
            return Ok(());
        }
        let Worktree {
            git, repo, owner, ..
        } = self.worktree;
        let found = resolve(git, Some(repo), *kind, key, owner).map_err(|error| reason(&error))?;
        if !matches!(found, Some((Source::Repo, _))) {
            let message = "post-write lookup did not find the repository's copy";
            return Err(FixedError::new(message).into());
        }
        plan.is_written = true;
        Ok(())
    }

    fn write_content(
        &self,
        plan: &mut Plan<'_>,
        text: &str,
        executable: bool,
    ) -> Result<(), Fault> {
        let kind = plan.candidate.kind;
        let write = AssetWrite {
            content: text.as_bytes(),
            expected: plan.existing.as_deref(),
            executable,
        };
        let parts = parts(plan.candidate)?;
        let fs = &self.worktree.context.fs;
        let written = write_asset(fs, &self.worktree.repo, &parts, write, |staged| {
            inspect_file(staged, kind).map(drop)
        });
        let Err(error) = written else {
            return Ok(());
        };
        if !error.is_changed() {
            return Err(reason(&error).into());
        }
        let relative = &plan.relative;
        plan.status = WriteStatus::Conflict;
        plan.reason = format!("target changed on disk after preflight: {relative}");
        if let Some(current) = error.current() {
            let current = unix_line_ends(String::from_utf8_lossy(current).into_owned());
            let (from, to) = (format!("a/{relative}"), format!("b/{relative}"));
            plan.diff = unified_diff(&current, text, &from, &to);
        }
        Ok(())
    }

    fn report(&self, plans: &[Plan<'_>], sources: &Sources) -> Outcome {
        let is_conflict = |plan: &Plan<'_>| plan.status == WriteStatus::Conflict;
        let has_conflict = plans.iter().any(is_conflict);
        let output = if self.as_json {
            self.json(plans, sources, has_conflict)
        } else {
            self.text(plans, sources)
        };
        Outcome::printed(output).with_code(if has_conflict { 3 } else { 0 })
    }

    fn json(&self, plans: &[Plan<'_>], sources: &Sources, has_conflict: bool) -> Vec<u8> {
        let mut report = Map::new();
        report.insert("dry_run".into(), self.dry_run.into());
        report.insert("results".into(), plans.iter().map(Plan::to_json).collect());
        report.insert("schema_version".into(), SCHEMA_VERSION.into());
        let status = if has_conflict { "conflict" } else { "ok" };
        report.insert("status".into(), status.into());
        if !sources.skipped_steering.is_empty() {
            let skipped = sources.skipped_steering.clone();
            report.insert("skipped_steering_files".into(), skipped.into());
        }
        if !sources.broken.is_empty() {
            let names = sources.broken.iter().map(|item| item.name.as_str());
            report.insert("skipped_catalog_entries".into(), names.collect());
        }
        self.worktree.emit(&report.into(), Emit::Json)
    }

    fn text(&self, plans: &[Plan<'_>], sources: &Sources) -> Vec<u8> {
        let mut lines = Vec::new();
        let prefix = if self.dry_run { "dry-run " } else { "" };
        for plan in plans {
            lines.push(format!(
                "{prefix}{}: {} [verdict={}] ({})",
                plan.status.as_str(),
                plan.relative,
                plan.verdict.word(),
                plan.reason
            ));
            if !plan.verdict.similar.is_empty() {
                let names = plan.verdict.similar.iter();
                let names: Vec<String> = names
                    .map(|(source, score)| format!("{source} ({score:?})"))
                    .collect();
                lines.push(format!("  similar_to: {}", names.join(", ")));
            }
            if !plan.diff.is_empty() {
                let diff = self.worktree.sanitizer.redact_diff(&plan.diff);
                lines.push(diff.trim_end_matches('\n').to_owned());
            }
        }
        let skipped = &sources.skipped_steering;
        if !skipped.is_empty() {
            let plural = if skipped.len() == 1 { "" } else { "s" };
            let names = skipped.join(", ").replace(['\r', '\n'], " ");
            lines.push(format!("warning: skipped steering file{plural}: {names}"));
        }
        for item in &sources.broken {
            lines.push(format!("warning: skipped {}: {}", item.name, item.error));
        }
        if lines.is_empty() {
            return Vec::new();
        }
        self.worktree.emit(&lines.join("\n").into(), Emit::Text)
    }
}

impl Plan<'_> {
    fn to_json(&self) -> Value {
        let Candidate {
            id,
            category,
            kind,
            key,
            provenance,
            body,
            ..
        } = self.candidate;
        let mut out = json!({
            "category": category,
            "dedupe_flags": self.verdict.flags,
            "diff": self.diff,
            "id": id,
            "key": key,
            "kind": kind.as_str(),
            "provenance": provenance,
            "reason": self.reason,
            "relative_path": self.relative,
            "similar_to": self.verdict.similar_json(),
            "status": self.status.as_str(),
            "verdict": self.verdict.word(),
            "verdict_reason": self.verdict.reason,
            // A capture can find that another program wrote the same text in the meantime.
            "written": self.is_written && self.status.writes(),
        });
        if self.is_written {
            out["resolved_origin"] = Source::Repo.as_str().into();
            if matches!(body, Body::Payload(_)) {
                out["validated"] = true.into();
            }
        }
        out
    }
}

fn parts(candidate: &Candidate) -> Result<Vec<&str>, FixedError> {
    let mut parts = vec![ROOT, candidate.kind.as_str()];
    parts.extend(validate_key(candidate.kind, &candidate.key)?);
    Ok(parts)
}

/// Reports each candidate whose file would be the folder of another one.
fn collisions(candidates: &[Candidate]) -> Vec<String> {
    let places: BTreeMap<(Kind, &str), &str> = candidates
        .iter()
        .map(|item| ((item.kind, item.key.as_str()), item.id.as_str()))
        .collect();
    let mut found = Vec::new();
    for (&(kind, key), id) in &places {
        for (at, _) in key.match_indices('/') {
            if let Some(file) = places.get(&(kind, &key[..at])) {
                found.push(format!("target path collision: '{file}' cannot be both a file and parent directory of '{id}'"));
            }
        }
    }
    found
}

/// Fails when a folder of the target exists but can't be listed or searched.
///
/// The catalog only skips such a folder, and a write into it would fail after the batch wrote its first files. The
/// plan reports a symlink on the way.
fn check_folders(repo: &Path, candidate: &Candidate) -> Result<(), FixedError> {
    let mut folder = repo.join(ROOT).join(candidate.kind.as_str());
    for part in candidate.key.split('/') {
        if folder.is_symlink() {
            return Ok(());
        }
        // The first call needs the permission to search the folder, the second one to list it.
        let state = fs::metadata(folder.join(".")).and_then(|_| fs::read_dir(&folder));
        match state {
            Ok(_) => folder.push(part),
            Err(error)
                if matches!(error.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) =>
            {
                return Ok(());
            }
            Err(error) => return Err(FixedError::from_io(&error)),
        }
    }
    Ok(())
}
