//! The text of `report.md`.

use super::checks::{DESCRIPTION_BUDGET, MODEL_INVOCABLE_BUDGET, UNREFERENCED};
use super::judgment::{Group, Refuted};
use super::report::TestLog;
use super::state::{Applied, Coverage, Finding, Phase, Plan, Severity, Static};

pub(super) const REMOVED: &str =
    "Removed. Offline tests unchanged; they check structure, not what an agent does.";
const CANDIDATE: &str = "A reviewer found no task that uses this. Unproven.";
const NO_HARNESS: &str = "not run (the installed copy has no tests or harness)";

/// Everything that a report shows.
pub(super) struct Report<'a> {
    pub(super) plan: &'a Plan,
    pub(super) checks: &'a Static,
    pub(super) findings: &'a [Finding],
    pub(super) groups: &'a [Group],
    pub(super) refuted: &'a Refuted,
    pub(super) before: Option<&'a TestLog>,
    pub(super) after: Option<&'a TestLog>,
    pub(super) applied: Option<&'a Applied>,
}

/// The findings by what the user can do with them.
struct Sorted<'a> {
    refuted: Vec<&'a Finding>,
    unverified: usize,
    active: Vec<&'a Finding>,
    actionable: Vec<&'a Finding>,
    /// Failing tests, which `apply` can't fix.
    tests: usize,
    /// Judgment findings with a proposal and no upheld verdict.
    not_upheld: usize,
    removals: Vec<&'a Finding>,
}

impl<'a> Sorted<'a> {
    fn new(findings: &'a [Finding]) -> Self {
        let with = |status: &'static str| findings.iter().filter(move |f| f.status == status);
        let active: Vec<&Finding> = findings
            .iter()
            .filter(|f| !matches!(f.status.as_str(), "refuted" | "unverified"))
            .collect();
        let held_back = |evidence: &str| {
            let changes = |f: &&&Finding| f.has_proposal() || f.removes_file();
            let held = active.iter().filter(changes);
            held.filter(|f| f.evidence == evidence && !f.is_actionable())
                .count()
        };
        Self {
            refuted: with("refuted").collect(),
            unverified: with("unverified").count(),
            tests: held_back("test"),
            not_upheld: held_back("judgment"),
            actionable: active
                .iter()
                .copied()
                .filter(|f| f.is_actionable())
                .collect(),
            removals: active
                .iter()
                .copied()
                .filter(|f| !f.removal_label.is_empty())
                .collect(),
            active,
        }
    }
}

/// Makes a text fit in one cell of a table.
fn cell(text: &str) -> String {
    text.replace('|', "\\|")
        .replace('\n', " ")
        .trim()
        .to_owned()
}

fn joined_or(items: &[String], empty: &str) -> String {
    if items.is_empty() {
        empty.to_owned()
    } else {
        items.join(", ")
    }
}

/// Joins the rows of a table, or says that there are none.
fn rows_or_none(rows: &[String]) -> String {
    if rows.is_empty() {
        "(none)".to_owned()
    } else {
        rows.join("\n")
    }
}

pub(super) fn render(report: &Report<'_>) -> String {
    let plan = report.plan;
    let sorted = Sorted::new(report.findings);
    let mut about = vec![
        plan.mode().to_owned(),
        format!("byte-stack {}", plan.version),
    ];
    if plan.is_source {
        about.extend([plan.head.clone(), plan.cleanliness.clone()]);
    }
    let sections = [
        format!("# Audit: {} ({})", plan.shown_target(), about.join(", ")),
        format!("## Summary\n{}", summary(report, &sorted).join("\n")),
        format!("## Scope\n{}", scope(report).join("\n")),
        format!(
            "## Findings\n| ID | Evidence | Kind | Sev | Where | Problem | Proposed | Status |\n\
             | --- | --- | --- | --- | --- | --- | --- | --- |\n{}",
            rows_or_none(&report.findings.iter().map(finding_row).collect::<Vec<_>>())
        ),
        approval(report, &sorted),
        format!(
            "## Refuted findings\n| ID | Finding | Refuter where | Evidence |\n| --- | --- | --- | --- |\n{}",
            rows_or_none(
                &sorted
                    .refuted
                    .iter()
                    .map(|f| refuted_row(f))
                    .collect::<Vec<_>>()
            )
        ),
        format!(
            "## Removal candidates\n| ID | Target | Label | Static | Tests | Eval | Patch |\n\
             | --- | --- | --- | --- | --- | --- | --- |\n{}",
            rows_or_none(
                &sorted
                    .removals
                    .iter()
                    .map(|f| removal_row(report, f))
                    .collect::<Vec<_>>()
            )
        ),
        format!(
            "## Coverage and passes not run\n{}\n",
            coverage(report).join("\n")
        ),
    ];
    sections.join("\n\n")
}

fn summary(report: &Report<'_>, sorted: &Sorted<'_>) -> Vec<String> {
    let active = sorted.active.len();
    let severities: Vec<String> = Severity::ALL
        .into_iter()
        .map(|severity| {
            let count = sorted.active.iter().filter(|f| f.severity == severity);
            (count.count(), severity)
        })
        .filter(|(count, _)| *count > 0)
        .map(|(count, severity)| format!("{count} {}", severity.name()))
        .collect();
    let actionable = sorted.actionable.len();
    let without = active - actionable - sorted.tests - sorted.not_upheld;
    let mut counts = vec![
        format!("{actionable} actionable"),
        format!("{without} with no proposed change"),
    ];
    if sorted.tests > 0 {
        counts.push(format!("{} report-only test", sorted.tests));
    }
    if sorted.not_upheld > 0 {
        counts.push(format!("{} not upheld", sorted.not_upheld));
    }
    let mut out = vec![
        format!(
            "- {active} active findings ({}): {}. Removal candidates: {}. Refuted: {}. Unverified: {}.",
            joined_or(&severities, "none"),
            counts.join(", "),
            sorted.removals.len(),
            sorted.refuted.len(),
            sorted.unverified,
        ),
        format!("- Tests: {}.", tests(report)),
        format!(
            "- Refuter: {}.",
            refuter(report.refuted, sorted.refuted.len())
        ),
        format!("- {}", measured(report.plan)),
    ];
    if report.groups.iter().any(|group| group.inline) {
        out.push("- Auditor: inline, not independent.".to_owned());
    }
    out.push(match report.applied {
        Some(applied) => format!("- Apply: {}.", apply(applied)),
        None if !report.plan.is_source => {
            "- Approval: installed copy is read-only; nothing applied.".to_owned()
        }
        None if report.plan.approve => {
            format!("- Approval: --approve set for {actionable} actionable finding(s).")
        }
        None => format!("- Approval: awaiting y/n for {actionable} actionable finding(s)."),
    });
    out
}

fn tests(report: &Report<'_>) -> String {
    let result = |log: Option<&TestLog>| match log {
        Some(log) if !log.ran && log.failed.is_empty() => "could not run".to_owned(),
        log => format!("{} failed", log.map_or(0, |log| log.failed.len())),
    };
    if !report.plan.is_source {
        NO_HARNESS.to_owned()
    } else if report.applied.is_some_and(|a| a.tests_could_not_run) {
        "tests could not run".to_owned()
    } else if report.after.is_some() {
        format!(
            "before {}, after {}",
            result(report.before),
            result(report.after)
        )
    } else if report.before.is_some() {
        format!("before {}", result(report.before))
    } else {
        "not run".to_owned()
    }
}

fn refuter(refuted: &Refuted, count: usize) -> String {
    match refuted {
        Refuted::NotNeeded | Refuted::NotRun => refuted.status().to_owned(),
        Refuted::Invalid(reason) => {
            format!("invalid: {reason} (no judgment finding upheld or refuted)")
        }
        Refuted::Done { inline: true, .. } => "inline, not independent".to_owned(),
        Refuted::Done { status, .. } => format!("{status} ({count} refuted)"),
    }
}

fn measured(plan: &Plan) -> String {
    let coverage = &plan.coverage;
    if !plan.is_source {
        return format!("Measured: {NO_HARNESS}.");
    }
    if !plan.paid {
        return "Measured: not run (pass --paid).".to_owned();
    }
    if !coverage.reachable {
        return "Measured: no eval coverage.".to_owned();
    }
    let weak = if coverage.weak {
        " (weak coverage: bmode reads it only as needed)"
    } else {
        ""
    };
    format!(
        "Measured (--paid): eligible cases {}; {} attempts, model {}, ${:.2} cap, worst case ${:.2}.{weak}",
        coverage.cases.join(", "),
        coverage.attempts,
        coverage.model,
        coverage.cap_usd,
        coverage.worst_case_usd,
    )
}

fn apply(applied: &Applied) -> String {
    let (patches, refactors) = (applied.applied.len(), applied.refactor_paths.len());
    if applied.phase == Phase::Applied {
        format!("{patches} removal patch(es) applied uncommitted; awaiting settle")
    } else if applied.revert_failed {
        format!(
            "revert FAILED ({}); residual paths: {}",
            applied.reason,
            joined_or(&applied.residual_paths, "unknown")
        )
    } else if applied.reverted {
        let reason = &applied.reason;
        let reason = reason.strip_prefix("reverted: ").unwrap_or(reason);
        format!("reverted ({reason}); {patches} removal patch(es), {refactors} refactor file(s)")
    } else {
        format!("settled ({patches} removal patch(es), {refactors} refactor file(s) uncommitted)")
    }
}

fn scope(report: &Report<'_>) -> Vec<String> {
    let plan = report.plan;
    let mut out = vec![
        format!("- Mode: {}", plan.mode()),
        format!("- Version: {}", plan.version),
    ];
    if plan.is_source {
        out.push(format!("- Commit: {} ({})", plan.head, plan.cleanliness));
    }
    if !plan.playbook.is_empty() {
        let path = super::checks::playbook_path(&plan.playbook);
        out.push(format!("- Playbook: {} (`{path}`)", plan.playbook));
    }
    out.push(format!(
        "- Markdown files assigned: {} in {} group(s)",
        plan.groups.iter().map(Vec::len).sum::<usize>(),
        plan.groups.len()
    ));
    for (group, files) in report.groups.iter().zip(&plan.groups) {
        let inline = if group.inline {
            " (inline, not independent)"
        } else {
            ""
        };
        let note = if group.reason.is_empty() {
            String::new()
        } else {
            format!(": {}", group.reason)
        };
        out.push(format!(
            "- Group {}: {}{inline}{note}",
            group.number, group.status
        ));
        let state = if group.status == "not run" {
            "assigned, not read"
        } else {
            "read"
        };
        out.extend(
            files
                .iter()
                .map(|file| format!("  - `{}` ({state})", file.path)),
        );
    }
    out
}

fn finding_row(finding: &Finding) -> String {
    let evidence = if finding.evidence == "judgment" {
        format!("judgment, {}", finding.confidence)
    } else {
        finding.evidence.to_owned()
    };
    let problem = if finding.quote.is_empty() {
        finding.problem.clone()
    } else {
        format!("\"{}\": {}", finding.quote, finding.problem)
    };
    format!(
        "| {} | {} | {} | {} | {} | {} | {} | {} |",
        finding.id,
        cell(&evidence),
        cell(&finding.kind),
        finding.severity.name(),
        cell(&format!("{}:{}", finding.path, finding.line)),
        cell(&problem),
        cell(&finding.proposed),
        finding.status
    )
}

fn approval(report: &Report<'_>, sorted: &Sorted<'_>) -> String {
    let mut note = String::new();
    if !report.plan.is_source {
        note += "Installed copy is read-only; nothing is applied even with `--approve`. ";
    }
    note += "Refuted, unverified, unupheld judgment findings, report-only test findings, \
             and findings with no proposed change (empty or starting with `None:`) are excluded; \
             only files under `plugins/byte-stack` are ever edited, and whole-file removal \
             candidates always propose removing the file.";
    if sorted.not_upheld > 0 {
        let why = match report.refuted {
            Refuted::Invalid(_) => "the refuter was invalid",
            Refuted::NotRun => "the refuter did not run",
            Refuted::NotNeeded | Refuted::Done { .. } => "the refuter did not uphold them",
        };
        note = format!(
            "{note} {} judgment finding(s) left out because {why}.",
            sorted.not_upheld
        );
    }
    let items = sorted.actionable.iter().map(|f| {
        let action = if f.has_proposal() {
            f.proposed.trim().to_owned()
        } else {
            format!("Remove `{}`.", f.path)
        };
        format!("- {} ({}:{}): {action}", f.id, f.path, f.line)
    });
    format!(
        "## Approval list\n{note}\n\n{}",
        rows_or_none(&items.collect::<Vec<_>>())
    )
}

fn refuted_row(finding: &Finding) -> String {
    let (place, evidence) = finding.refuter.clone().unwrap_or_default();
    format!(
        "| {} | {} | {} | {} |",
        finding.id,
        cell(&format!("{}:{}", finding.path, finding.line)),
        cell(&place),
        cell(&evidence)
    )
}

fn removal_row(report: &Report<'_>, finding: &Finding) -> String {
    let Coverage {
        reachable, note, ..
    } = &report.plan.coverage;
    let label = finding.removal_label.as_str();
    let checks = match label {
        "removed" => REMOVED,
        "keep" if !finding.keep_reason.is_empty() => &finding.keep_reason,
        "candidate" => CANDIDATE,
        _ if finding.kind == "unreferenced file" => UNREFERENCED,
        _ => "judgment only",
    };
    let tests = if label == "removed" {
        "unchanged"
    } else if report.plan.is_source && report.before.is_some() {
        "before recorded"
    } else {
        "not run"
    };
    let eval = if !reachable {
        note
    } else if report.plan.paid {
        "pending approved run"
    } else {
        "not run (pass --paid)"
    };
    let patch = if finding.patch.is_empty() {
        "none"
    } else {
        &finding.patch
    };
    format!(
        "| {} | {} | {label} | {} | {tests} | {} | {} |",
        finding.id,
        cell(&finding.path),
        cell(checks),
        cell(eval),
        cell(patch)
    )
}

fn coverage(report: &Report<'_>) -> Vec<String> {
    let (plan, eval) = (report.plan, &report.plan.coverage);
    let mut out = Vec::new();
    if !plan.is_source {
        out.push(format!("- Tests, measured, apply: {NO_HARNESS}."));
    }
    if eval.reachable && plan.paid && plan.is_source {
        let weak = if eval.weak {
            format!(" {}", eval.note)
        } else {
            String::new()
        };
        out.push(format!(
            "- Eval slice: {}; model {}; worst case ${:.2} ({} attempts, ${:.2} cap).{weak} \
             Run held-out cases once before a decision: `python3 -m evals.run ab --held-out --model <model-id> \
             --attempts {} --max-budget-usd {} --change <patch>`",
            eval.cases.join(", "),
            eval.model,
            eval.worst_case_usd,
            eval.attempts,
            eval.cap_usd,
            eval.attempts,
            eval.cap_usd,
        ));
    } else {
        out.push(format!("- Eval coverage: {}", eval.note));
    }
    if !plan.playbook.is_empty() {
        out.push(
            "- Unreferenced-file checks: skipped in playbook mode (one playbook cannot prove a shared file unused)."
                .to_owned(),
        );
    }
    if plan.full {
        out.push(format!(
            "- Total description characters: {} across {} skills (budget {DESCRIPTION_BUDGET}).",
            report.checks.description_chars, report.checks.total_skills
        ));
        out.push(format!(
            "- Model-invocable description characters: {} (budget {MODEL_INVOCABLE_BUDGET}).",
            report.checks.model_invocable_chars
        ));
        let collisions = report.before.map_or(&[][..], |log| &log.collisions);
        if !collisions.is_empty() {
            out.push("- Routing collision warnings:".to_owned());
            out.extend(collisions.iter().map(|line| format!("  - {line}")));
        }
    }
    if let Some(applied) = report.applied {
        if !applied.refactor_paths.is_empty() {
            let paths = applied.refactor_paths.join(", ");
            out.push(format!("- Refactor files recorded: {paths}."));
        }
        if applied.revert_failed {
            let paths = joined_or(&applied.residual_paths, "unknown");
            out.push(format!("- Residual paths after failed revert: {paths}."));
        }
    }
    out
}
