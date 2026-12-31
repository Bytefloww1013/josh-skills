//! `report`: joins the static checks, the test log and the reviews into `findings.json` and `report.md`.

use std::collections::BTreeMap;
use std::fs;
use std::io;
use std::path::Path;

use byte_stack_core::fs_safe::{write_json_atomic, write_text_atomic};
use byte_stack_core::git::git_blob_sha1;
use byte_stack_core::json::{Layout, Style, dumps};
use byte_stack_core::rx::{rx, strip, unix_line_ends};
use serde_json::{Value, json};

use super::judgment::{Refuted, merged, read_group, refute};
use super::markdown::{self, Report};
use super::plan::{fill, template};
use super::state::{Applied, Finding, Plan, Severity, Static, require};
use super::{Done, PLUGIN_DIR, Plugin, is_plain_file, run_dir, write_text};
use crate::context::{Context, read_file};

rx!(RAN_TESTS = r"(?m)^Ran [1-9][0-9]* tests? in ");
rx!(TEST_FAILED = concat!(
    r"^(?:FAIL|ERROR):\s+(?:([A-Za-z0-9_]+)\s+\(unittest\.loader\._FailedTest",
    r"|[^\s]+\s+\(([A-Za-z0-9_]+)\.)"
));
rx!(MODULE_ENDED = r"^=== (test_[a-z0-9_]+) \((.*)\) ===$");

/// Reports a log or an output in which at least one test ran.
pub(super) fn ran_tests(text: &str) -> bool {
    RAN_TESTS.is_match(text, false)
}

/// How a test module ended. Only [`Self::Passed`] is a pass, in memory and in a log.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Ended {
    Passed,
    /// The exit code, or minus the signal number when a signal ended the module.
    Failed(i32),
    TimedOut,
    /// Python did not start.
    CouldNotRun,
}

impl Ended {
    /// The text of a pass in a log. Each other text is a failure.
    const PASSED: &'static str = "exit 0";

    pub(super) const fn from_code(code: i32) -> Self {
        if code == 0 {
            Self::Passed
        } else {
            Self::Failed(code)
        }
    }

    /// Returns the line of a log that comes before the output of a module.
    pub(super) fn heading(self, module: &str) -> String {
        let how = match self {
            Self::Passed => Self::PASSED.to_owned(),
            Self::Failed(code) if code < 0 => format!("signal {}", code.unsigned_abs()),
            Self::Failed(code) => format!("exit {code}"),
            Self::TimedOut => "timed out".to_owned(),
            Self::CouldNotRun => "could not run".to_owned(),
        };
        format!("=== {module} ({how}) ===")
    }

    /// Returns the module that a heading names, when it did not pass.
    fn failed_module(line: &str) -> Option<&str> {
        let groups = MODULE_ENDED.groups(line)?;
        match groups[..] {
            [_, Some(module), how] if how != Some(Self::PASSED) => Some(module),
            _ => None,
        }
    }
}

/// The log of one run of the test modules.
#[derive(Debug)]
pub(super) struct TestLog {
    /// The modules that failed, in name order.
    pub(super) failed: Vec<String>,
    /// Whether the log is complete. A failure can be in the part that is gone.
    whole: bool,
    /// Whether any test ran, and the log is complete.
    pub(super) ran: bool,
    /// The lines that warn about skill descriptions that are too close to each other.
    pub(super) collisions: Vec<String>,
}

impl TestLog {
    /// The start of the last line of a complete log.
    const END: &'static str = "=== end of the log, ";

    /// Returns the last line for the text before it. The size keeps a line that an older program copied from the output
    /// of a module from looking like this one.
    fn end(text: &str) -> String {
        format!("{}{} bytes ===\n", Self::END, text.len())
    }

    /// Writes a log in one step. The start of the last line is taken out of `text`, so it stands in a log only once.
    pub(super) fn write(path: &Path, text: &str) -> Done {
        // `read` changes the line ends too, and a new line must not appear there.
        let text = unix_line_ends(text.to_owned()).replace(Self::END, "=== end of a log, ");
        let end = Self::end(&text);
        Ok(write_text_atomic(path, &(text + &end))?)
    }

    /// Returns why the tests in this log prove nothing.
    pub(super) const fn problem(&self) -> Option<&'static str> {
        if !self.whole {
            Some(
                "tests-before.log is cut off or from an older version. Run `audit tests` again before `audit apply`",
            )
        } else if !self.ran {
            Some("tests before apply did not run")
        } else {
            None
        }
    }

    fn is_whole(text: &str) -> bool {
        text.rfind(Self::END)
            .is_some_and(|at| text[at..] == Self::end(&text[..at]))
    }

    /// Reads a log, or returns `None` when the audit's folder has no such file.
    pub(super) fn read(path: &Path) -> Done<Option<Self>> {
        if !is_plain_file(path) {
            return Ok(None);
        }
        let bytes = read_file(path)?;
        Ok(Some(Self::parse(&unix_line_ends(
            String::from_utf8_lossy(&bytes).into_owned(),
        ))))
    }

    fn parse(text: &str) -> Self {
        let mut failed: Vec<String> = text
            .lines()
            .filter_map(|line| {
                let line = strip(line);
                let failed = Ended::failed_module(line).or_else(|| {
                    let groups = TEST_FAILED.groups(line)?;
                    groups.into_iter().skip(1).flatten().next()
                });
                failed.map(str::to_owned)
            })
            .collect();
        failed.sort();
        failed.dedup();
        let collisions = text
            .lines()
            .filter(|line| {
                let line = line.to_lowercase();
                line.contains("warning")
                    && (line.contains("collision") || line.contains("similarity"))
            })
            .map(|line| strip(line).to_owned())
            .collect();
        let whole = Self::is_whole(text);
        Self {
            failed,
            whole,
            ran: whole && ran_tests(text),
            collisions,
        }
    }
}

pub(super) fn run(context: &Context, plugin: &Plugin, args: &[String]) -> Done {
    let raw = match args {
        _ if args.iter().any(|arg| arg.starts_with('-')) => return Err("unknown option".into()),
        [] => return Err("usage error: RUN_DIR is required".into()),
        [raw] => raw,
        _ => return Err("usage error: expected one RUN_DIR".into()),
    };
    write(plugin, &run_dir(context, raw)?)
}

/// Writes the report from the files in the audit's folder.
pub(super) fn write(plugin: &Plugin, folder: &Path) -> Done {
    let snapshot = folder.join("plugin");
    if !snapshot.symlink_metadata().is_ok_and(|meta| meta.is_dir()) {
        return Err("RUN_DIR is missing plan output".into());
    }
    let plan = require(folder, "plan.json", Plan::parse)?;
    let mut checks = require(folder, "static.json", Static::parse)?;
    let before = TestLog::read(&folder.join("tests-before.log"))?;
    let after = TestLog::read(&folder.join("tests-after.log"))?;

    let mut findings = std::mem::take(&mut checks.findings);
    for (finding, number) in findings.iter_mut().zip(1..) {
        finding.id = format!("S-{number:02}");
    }
    let failed = before.iter().flat_map(|log| &log.failed);
    findings.extend(
        failed
            .zip(1..)
            .map(|(module, number)| failing(module, number)),
    );

    let mut groups = Vec::new();
    let mut judged = Vec::new();
    for number in 1..=plan.groups.len() {
        let (group, found) = read_group(folder, number);
        groups.push(group);
        judged.extend(found);
    }
    let mut judged = merged(judged);
    let refuted = refute(folder, &mut judged);
    brief_refuter(plugin, folder, &judged, &refuted)?;
    findings.extend(judged);

    let applied = folder
        .join("apply.json")
        .symlink_metadata()
        .is_ok()
        .then(|| require(folder, "apply.json", Applied::parse))
        .transpose()?;
    add_patches(folder, &mut findings, applied.is_some())?;
    for finding in &mut findings {
        let outcome = applied
            .as_ref()
            .and_then(|all| all.outcomes.get(&finding.id));
        if let Some(outcome) = outcome.filter(|outcome| !outcome.label.is_empty()) {
            finding.removal_label.clone_from(&outcome.label);
            finding.keep_reason.clone_from(&outcome.reason);
        }
    }
    let out = json!({
        "mode": plan.mode(),
        "version": plan.version,
        "target": plan.shown_target(),
        "paid": plan.paid,
        "approve": plan.approve,
        "groups": groups.iter().map(super::judgment::Group::json).collect::<Value>(),
        "refuter_status": refuted.status(),
        "refuter_inline": refuted.is_inline(),
        "refuter_reason": refuted.reason(),
        "findings": findings.iter().map(Finding::json).collect::<Value>(),
    });
    write_json_atomic(&folder.join("findings.json"), &out)?;
    let report = Report {
        plan: &plan,
        checks: &checks,
        findings: &findings,
        groups: &groups,
        refuted: &refuted,
        before: before.as_ref(),
        after: after.as_ref(),
        applied: applied.as_ref(),
    };
    write_text(&folder.join("report.md"), &markdown::render(&report))
}

fn failing(module: &str, number: usize) -> Finding {
    Finding {
        id: format!("T-{number:02}"),
        evidence: "test",
        status: "test".to_owned(),
        kind: "test failure".to_owned(),
        severity: Severity::High,
        confidence: "high".to_owned(),
        path: format!("tests/{module}.py"),
        line: 1,
        problem: format!("Test module `{module}` failed before apply."),
        proposed: format!("Fix failing test module `{module}`."),
        ..Finding::default()
    }
}

/// Writes the refuter's brief while its verdicts are missing, and removes it once they are not.
fn brief_refuter(plugin: &Plugin, folder: &Path, judged: &[Finding], refuted: &Refuted) -> Done {
    let path = folder.join("refute-brief.md");
    let proven = judged
        .iter()
        .filter(|finding| finding.status != "unverified");
    // The refuter gets the claim and its place, and not how sure or how severe the reviewer finds it.
    let claims: Value = proven
        .map(|finding| {
            json!({
                "id": finding.id,
                "path": finding.path,
                "line": finding.line,
                "quote": finding.quote,
                "claim": finding.problem,
            })
        })
        .collect();
    if matches!(refuted, Refuted::NotNeeded | Refuted::Done { .. }) {
        return match fs::remove_file(path) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error.into()),
            Ok(()) | Err(_) => Ok(()),
        };
    }
    if claims.as_array().is_some_and(Vec::is_empty) {
        return Ok(());
    }
    let style = Style {
        layout: Layout::Indented,
        ..Style::default()
    };
    let values = BTreeMap::from([
        ("SNAPSHOT_DIR", folder.join("plugin").display().to_string()),
        (
            "REFUTE_OUT",
            folder.join("refute.json").display().to_string(),
        ),
        ("CLAIMS_JSON", dumps(&claims, style)),
    ]);
    write_text(
        &path,
        &fill(&template(&plugin.root, "refuter.md")?, &values)?,
    )
}

/// Adds a patch to each whole-file removal. The patches are made anew until the removals are applied.
fn add_patches(folder: &Path, findings: &mut [Finding], is_applied: bool) -> Done {
    let patches = folder.join("patches");
    let meta = patches.symlink_metadata();
    if meta.as_ref().is_ok_and(fs::Metadata::is_symlink) {
        return Err("RUN_DIR patches path must not be a symlink".into());
    }
    if meta.as_ref().is_ok_and(|meta| !meta.is_dir()) {
        return Err("RUN_DIR patches path must be a directory".into());
    }
    if !is_applied {
        if meta.is_ok() {
            fs::remove_dir_all(&patches)?;
        }
        fs::create_dir(&patches)?;
    }
    for finding in findings {
        if !(finding.is_actionable() && finding.removes_file()) {
            continue;
        }
        let file = finding.path.rsplit('/').next().unwrap_or_default();
        let name = format!("{}-{file}.patch", finding.id.to_lowercase());
        let path = patches.join(&name);
        let is_there = if is_applied {
            is_plain_file(&path)
        } else if let Some(patch) = delete_patch(&folder.join("plugin"), &finding.path) {
            write_text(&path, &patch)?;
            true
        } else {
            false
        };
        if is_there {
            finding.patch = format!("patches/{name}");
        }
    }
    Ok(())
}

/// Makes a Git patch that deletes a text file of the plugin, or returns `None` for a file that is no text.
fn delete_patch(snapshot: &Path, path: &str) -> Option<String> {
    use std::os::unix::fs::PermissionsExt as _;

    let file = snapshot.join(path);
    let meta = file.symlink_metadata().ok().filter(fs::Metadata::is_file)?;
    let text = String::from_utf8(fs::read(&file).ok()?).ok()?;
    if text.contains('\0') {
        return None;
    }
    let is_executable = meta.permissions().mode() & 0o100 != 0;
    let mode = if is_executable { "100755" } else { "100644" };
    let name = format!("{PLUGIN_DIR}/{path}");
    let id = git_blob_sha1(text.as_bytes());
    let mut diff = format!(
        "diff --git a/{name} b/{name}\ndeleted file mode {mode}\nindex {id}..{:040}\n--- a/{name}\n+++ /dev/null\n",
        0
    );
    if !text.is_empty() {
        let count = text.split_inclusive('\n').count();
        diff = format!("{diff}@@ -1,{count} +0,0 @@\n");
        for row in text.split_inclusive('\n') {
            diff.push('-');
            diff += row;
        }
        if !text.ends_with('\n') {
            diff += "\n\\ No newline at end of file\n";
        }
    }
    Some(diff)
}

#[cfg(test)]
mod tests {
    use std::fs;

    use super::{Ended, TestLog};

    #[test]
    fn only_a_pass_reads_as_a_pass() {
        for ended in [
            Ended::from_code(0),
            Ended::from_code(1),
            Ended::from_code(-11),
            Ended::TimedOut,
            Ended::CouldNotRun,
        ] {
            let log = TestLog::parse(&ended.heading("test_a"));
            assert_eq!(log.failed.is_empty(), ended == Ended::Passed, "{ended:?}");
        }
        // An older program wrote a signal as a negative code.
        assert_eq!(
            TestLog::parse("=== test_a (exit -11) ===\n").failed,
            ["test_a"]
        );
    }

    /// Writes a log, and returns its text.
    fn written(name: &str, text: &str) -> String {
        let name = format!("byte-stack-log-{name}-{}", std::process::id());
        let path = std::env::temp_dir().join(name);
        TestLog::write(&path, text).unwrap();
        let whole = fs::read_to_string(&path).unwrap();
        fs::remove_file(&path).unwrap();
        whole
    }

    #[test]
    fn a_log_that_was_cut_off_counts_as_not_run() {
        let passed = Ended::Passed.heading("test_a");
        let text = format!("{passed}\nRan 1 test in 0.1s\n");
        let whole = written("cut", &format!("{text}=== test_b (exit 1) ===\n"));
        let log = TestLog::parse(&whole);
        assert_eq!((log.failed, log.ran), (vec!["test_b".to_owned()], true));
        for end in 0..whole.len() {
            assert!(!TestLog::parse(&whole[..end]).ran, "{:?}", &whole[..end]);
        }
    }

    #[test]
    fn a_module_cannot_print_the_last_line_of_a_log() {
        let heading = Ended::Passed.heading("test_a");
        let start = format!("{heading}\nRan 1 test in 0.1s\n");
        // The module knows the size of all text before its line, and it can end a line in two other ways.
        for before in ["", "x\r", "x\r\n"] {
            let known = start.clone() + &before.replace("\r\n", "\n").replace('\r', "\n");
            let forged = TestLog::end(&known);
            let text = format!("{start}{before}{forged}=== test_b (exit 1) ===\n");
            let whole = written("forged", &text);
            assert!(TestLog::parse(&whole).ran);
            for end in 0..whole.len() {
                assert!(!TestLog::parse(&whole[..end]).ran, "{:?}", &whole[..end]);
            }
        }
        // An older program copied each line as it was.
        for line in [
            "=== end of the log ===\n",
            "=== end of the log, 9 bytes ===\n",
        ] {
            assert!(!TestLog::parse(&(start.clone() + line)).ran, "{line}");
        }
    }

    #[test]
    fn a_log_names_failed_modules_and_collision_warnings() {
        let parse = |text: &str| TestLog::parse(&(text.to_owned() + &TestLog::end(text)));
        let log = parse(concat!(
            "=== test_a (exit 1) ===\nFAIL: test_x (test_b.Case.test_x)\n",
            "ERROR: test_c (unittest.loader._FailedTest.test_c)\n",
            "=== test_d (exit 0) ===\n  Warning: collision of x and y\nRan 2 tests in 0.1s\n",
        ));
        assert_eq!(log.failed, ["test_a", "test_b", "test_c"]);
        assert_eq!(log.collisions, ["Warning: collision of x and y"]);
        assert!(log.ran);
        assert!(!parse("Ran 0 tests in 0.0s\n").ran);
    }
}
