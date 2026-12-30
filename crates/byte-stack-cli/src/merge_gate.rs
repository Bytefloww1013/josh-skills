//! Runs the review check, the drift check and the repository's own check on a pull request before its merge.

use std::fmt::Write;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use byte_stack_core::assets::{DriftReport, find_pinned_cache_matches};
use byte_stack_core::fs_safe::checked;
use byte_stack_core::git::clean_git_env;
use byte_stack_core::json::{Style, dumps};
use byte_stack_core::proc::{Call, is_executable, time_limit};
use byte_stack_core::rx::is_printable;
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use crate::args::{Args, Spec, Stop};
use crate::assets::Drift;
use crate::context::Context;
use crate::outcome::{Outcome, plain_json};
use crate::pr_status::{Review, Target, number};

const TOOL: &str = "merge_gate";
const HELP: &str = include_str!("help/merge_gate.txt");

const SPEC: Spec = Spec {
    flags: &["--json", "--allow-repo-check"],
    values: &["--repo", "--manifest", "--project", "--method"],
    lists: &["--scan"],
};

/// The check reads every file of the plugin twice. `BYTE_STACK_DRIFT_TIMEOUT` changes the limit for a slow disk.
const DRIFT_TIMEOUT: Duration = Duration::from_secs(120);
const REPO_CHECK_TIMEOUT: Duration = Duration::from_secs(120);

/// The folder and the name of a repository's own check. The file can have any extension.
const REPO_CHECK_FOLDER: [&str; 2] = [".byte-stack", "scripts"];
const REPO_CHECK_NAME: &str = "pr_review_status";

/// The version of the JSON that the gate and a repository's own check exchange.
const REPO_CHECK_SCHEMA: u64 = 1;

/// The most blockers that a repository's own check can give, and the longest one in characters.
const MAX_REPO_BLOCKERS: usize = 100;
const MAX_REPO_BLOCKER: usize = 500;

const RECOVERY: [&str; 6] = [
    "Stop. Don't merge and don't start the next issue.",
    "Fix each file that a `pinned:` line names, so that it holds no versioned plugin cache path.",
    "If the drift check printed `orphaned:`, the loaded plugin was replaced. From then on, use the new root on its \
     `target:` line as <bmode directory> for every record, resolve, check and merge gate.",
    "Read each changed or added file again from the new root, and each changed watched file. Apply any new gate.",
    "Record the new state (make a manifest in a run folder outside the repository if the run has none): \
     sh \"<bmode directory>/bin/launch.sh\" byte-stack assets record --out <manifest> [--watch <file> ...] \
     [--project <session project dir>]. Name every file that the run already watched. \
     Pass the manifest to the merge gate with --manifest from now on. \
     If `record` exits 1 with `superseded by:`, switch to the root it names, read the files it lists, and record again \
     there.",
    "Report the version change.",
];

const SAVE_AS_LOG: &str = "This output holds a versioned plugin cache path. If you save it in a run folder, the next \
                           drift check reports the file, so keep it outside of the folders that the check scans.";

/// What the gate found.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Verdict {
    Passed,
    Blocked,
    /// A check gave no result, so nobody may merge on this answer.
    Unknown,
}

impl Verdict {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Passed => "passed",
            Self::Blocked => "blocked",
            Self::Unknown => "unknown",
        }
    }

    const fn exit_code(self) -> i32 {
        match self {
            Self::Passed => 0,
            Self::Blocked => 1,
            Self::Unknown => 2,
        }
    }
}

/// What happened to the repository's own check.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RepoCheck {
    Absent,
    /// The repository has one, and nobody allowed it to run.
    NotRun,
    Ran,
    Failed,
}

impl RepoCheck {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Absent => "absent",
            Self::NotRun => "not run",
            Self::Ran => "ran",
            Self::Failed => "failed",
        }
    }
}

#[derive(Debug)]
struct Gate {
    review: Review,
    drift: Option<DriftReport>,
    repo_check: RepoCheck,
    /// The checks that gave no result, each with its reason.
    errors: Vec<FixedError>,
    notes: Vec<&'static str>,
    blockers: Vec<String>,
    /// Whether the drift check added a blocker.
    is_stale: bool,
    method: String,
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let parsed = SPEC.parse(args, false).and_then(|args| {
        let [pr] = args.exactly()?;
        let method = args.value("--method").unwrap_or("squash");
        if !matches!(method, "squash" | "merge" | "rebase") {
            return Err(Stop::Usage);
        }
        Ok((pr.to_owned(), args))
    });
    let (pr, args) = match parsed {
        Ok(parsed) => parsed,
        Err(stop) => return stop.outcome(TOOL, HELP),
    };
    match Gate::check(context, &pr, &args) {
        Ok(gate) => gate.outcome(args.has("--json")),
        Err(error) => {
            let prefix = FixedError::new("the review check could not run: ");
            Outcome::failed(TOOL, &prefix.joined(&error))
        }
    }
}

fn find(context: &Context, pr: &str, repo: Option<&str>) -> Result<Target, FixedError> {
    Target::find(context, pr, repo).map_err(|error| {
        if repo.is_none() && number(pr).is_some() {
            error
        } else {
            FixedError::new("give a PR URL, or a PR number with --repo OWNER/NAME")
        }
    })
}

/// Runs the drift check with a time limit. It reads files and folders, so a slow disk could hold it for long.
fn drift(context: &Context, args: &Args) -> Result<DriftReport, FixedError> {
    let limit = time_limit(&context.env, "BYTE_STACK_DRIFT_TIMEOUT", DRIFT_TIMEOUT);
    let (send, receive) = mpsc::channel();
    let context = context.clone();
    let manifest = args.value("--manifest").map(PathBuf::from);
    let scan: Option<Vec<PathBuf>> = args
        .has("--scan")
        .then(|| args.all("--scan").map(PathBuf::from).collect());
    let project = args.value("--project").map(str::to_owned);
    thread::spawn(move || {
        let request = Drift {
            cwd: &context.cwd,
            manifest: manifest.as_deref(),
            scan: scan.as_deref(),
            project: project.as_deref(),
        };
        // The gate may have stopped waiting. Then nobody needs the report.
        drop(send.send(request.check_bmode(&context)));
    });
    match receive.recv_timeout(limit) {
        Ok(report) => report,
        Err(mpsc::RecvTimeoutError::Timeout) => Err(FixedError::new("it did not finish in time")),
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            Err(FixedError::new("it stopped on an unexpected error"))
        }
    }
}

fn drift_blockers(drift: &DriftReport) -> Vec<String> {
    let mut found = Vec::new();
    if !drift.drifts.is_empty() || drift.loaded.orphaned {
        found.push(
            "plugin drift: the installed plugin no longer matches the copy this run loaded"
                .to_owned(),
        );
    }
    if !drift.watched.is_empty() {
        let count = drift.watched.len();
        found.push(format!("watched files changed or removed: {count}"));
    }
    if !drift.pins.hits.is_empty() {
        let count = drift.pins.hits.len();
        found.push(format!("pinned plugin cache paths found: {count}"));
    }
    found
}

/// Finds the repository's own check. It is not checked yet whether the file can run.
fn find_repo_check(root: &Path) -> Result<Option<PathBuf>, FixedError> {
    let folder = checked(root, &REPO_CHECK_FOLDER).map_err(|error| error.reason().clone())?;
    if !folder.is_dir() {
        return Ok(None);
    }
    let from_io = |error| FixedError::from_io(&error);
    let mut found = None;
    for entry in folder.read_dir().map_err(from_io)? {
        let entry = entry.map_err(from_io)?;
        let name = entry.file_name();
        let is_check = name
            .to_str()
            .and_then(|name| name.strip_prefix(REPO_CHECK_NAME))
            .is_some_and(|rest| rest.is_empty() || rest.starts_with('.'));
        if is_check && found.replace(entry.path()).is_some() {
            return Err(FixedError::new(
                "two files have the name pr_review_status; keep one of them",
            ));
        }
    }
    Ok(found)
}

/// Runs the repository's own check and returns its blockers. Its output is never repeated when it is wrong.
fn run_repo_check(
    context: &Context,
    root: &Path,
    program: &Path,
    target: &Target,
    head: &str,
) -> Result<Vec<String>, FixedError> {
    let is_file = program
        .symlink_metadata()
        .is_ok_and(|found| found.is_file());
    if !is_file || !is_executable(program) {
        return Err(FixedError::new("it must be an executable regular file"));
    }
    let input = json!({
        "schema_version": REPO_CHECK_SCHEMA, "pr": target.number,
        "repo": format!("{}/{}", target.owner, target.name), "head": head,
    });
    let limit = time_limit(
        &context.env,
        "BYTE_STACK_REPO_CHECK_TIMEOUT",
        REPO_CHECK_TIMEOUT,
    );
    let program = program
        .to_str()
        .ok_or(FixedError::new("its path is not valid UTF-8"))?;
    let no_args: [&str; 0] = [];
    let call = Call::new(program, no_args, clean_git_env(&context.env), limit)
        .cwd(root)
        .stdin(dumps(&input, Style::SORTED));
    let output = context.runner.run(&call).map_err(|error| {
        FixedError::new(if error.is_timeout() {
            "it did not finish in time"
        } else {
            "it did not start or printed too much"
        })
    })?;
    if !output.success() {
        let code = i64::from(output.code);
        return Err(FixedError::counted("it ended with exit code ", code, ""));
    }
    parse_blockers(&output.stdout, head).ok_or(FixedError::new(
        "its answer does not have the form that the merge gate needs",
    ))
}

/// Reads the answer of a repository's own check. Any other shape gives `None`.
fn parse_blockers(output: &[u8], head: &str) -> Option<Vec<String>> {
    let answer: Value = serde_json::from_slice(output).ok()?;
    let answer = answer.as_object()?;
    let is_right = answer.len() == 3
        && answer.get("schema_version")?.as_u64()? == REPO_CHECK_SCHEMA
        && answer.get("head")?.as_str()? == head;
    let blockers = answer.get("blockers")?.as_array()?;
    if !is_right || blockers.len() > MAX_REPO_BLOCKERS {
        return None;
    }
    blockers
        .iter()
        .map(|blocker| {
            let text = blocker.as_str()?.trim();
            // One printable line can't look like another part of the gate's output.
            let is_line =
                !text.is_empty() && text.chars().count() <= MAX_REPO_BLOCKER && is_printable(text);
            is_line.then(|| format!("the repo's own check: {text}"))
        })
        .collect()
}

impl Gate {
    /// Runs every check. An error means that the first read of the pull request gave no result, so nothing else ran.
    fn check(context: &Context, pr: &str, args: &Args) -> Result<Self, FixedError> {
        let target = find(context, pr, args.value("--repo"))?;
        // GitHub's answer comes first and always counts. Nothing after it can remove one of its blockers.
        let review = Review::fetch(context, &target)?;
        let mut gate = Self {
            review,
            drift: None,
            repo_check: RepoCheck::Absent,
            errors: Vec::new(),
            notes: Vec::new(),
            blockers: Vec::new(),
            is_stale: false,
            method: args.value("--method").unwrap_or("squash").to_owned(),
        };
        let mut added = Vec::new();
        match drift(context, args) {
            Ok(report) => {
                added = drift_blockers(&report);
                gate.is_stale = !added.is_empty();
                gate.drift = Some(report);
            }
            Err(error) => gate.failed("drift check: ", &error),
        }
        match gate.own_check(context, &target, args.has("--allow-repo-check")) {
            Ok(blockers) => added.extend(blockers),
            Err(error) => {
                gate.repo_check = RepoCheck::Failed;
                gate.failed("the repo's own check: ", &error);
            }
        }
        match Review::fetch(context, &target) {
            Ok(latest) if latest.head == gate.review.head => gate.review = latest,
            Ok(latest) => added.push(format!(
                "the head moved to {} while the checks ran, so the output above is about an older commit",
                latest.head
            )),
            Err(error) => gate.failed("second read of the PR: ", &error),
        }
        gate.blockers.clone_from(&gate.review.blockers);
        gate.blockers.extend(added);
        if args.value("--manifest").is_none() {
            gate.notes.push(if args.has("--scan") {
                "No --manifest was given, so the drift check did not cover watched files or edits to the loaded copy."
            } else {
                "No --manifest was given, so the drift check did not cover watched files, edits to the loaded copy or \
                 pinned paths."
            });
        }
        Ok(gate)
    }

    fn failed(&mut self, which: &'static str, error: &FixedError) {
        self.errors.push(FixedError::new(which).joined(error));
    }

    /// Looks for the repository's own check, and runs it when the caller allows that.
    fn own_check(
        &mut self,
        context: &Context,
        target: &Target,
        is_allowed: bool,
    ) -> Result<Vec<String>, FixedError> {
        let found = match context.git().checkout(&context.cwd) {
            Ok(None) => None,
            Ok(Some(root)) => find_repo_check(&root)?.map(|program| (root, program)),
            Err(_) => {
                return Err(FixedError::new(
                    "could not look for it; make sure that `git status` works in this folder",
                ));
            }
        };
        let Some((root, program)) = found else {
            if is_allowed {
                self.notes.push(
                    "--allow-repo-check was given, but this repository has no check of its own.",
                );
            }
            return Ok(Vec::new());
        };
        if !is_allowed {
            self.repo_check = RepoCheck::NotRun;
            self.notes.push(
                "This repository has its own .byte-stack/scripts/pr_review_status check. The gate did not run it. Pass \
                 --allow-repo-check to run it and add its blockers.",
            );
            return Ok(Vec::new());
        }
        let blockers = run_repo_check(context, &root, &program, target, &self.review.head)?;
        self.repo_check = RepoCheck::Ran;
        Ok(blockers)
    }

    const fn verdict(&self) -> Verdict {
        if !self.errors.is_empty() {
            Verdict::Unknown
        } else if !self.blockers.is_empty() {
            Verdict::Blocked
        } else {
            Verdict::Passed
        }
    }

    fn next_steps(&self) -> Vec<String> {
        match self.verdict() {
            Verdict::Passed => Vec::new(),
            Verdict::Unknown => vec![
                "Stop and report the check that could not run. Don't merge on an unknown result."
                    .to_owned(),
            ],
            Verdict::Blocked => {
                let recover = "Follow the recovery steps under the drift check.".to_owned();
                let mut steps: Vec<String> = self.is_stale.then_some(recover).into_iter().collect();
                steps.extend(self.review.next_steps("the merge gate"));
                steps
            }
        }
    }

    /// Lists what no program can judge.
    fn confirm(&self) -> Vec<String> {
        let seen = &self.review.checks;
        let mut confirm = vec![
            "The user approved this merge.".to_owned(),
            "Every review finding has a recorded outcome, including each one in the reviews and comments above."
                .to_owned(),
            if seen.is_empty() {
                "No checks were seen on this head. A workflow that has not started yet looks the same as no workflow."
                    .to_owned()
            } else {
                format!(
                    "The checks you expect are all here. Seen on this head: {}.",
                    seen.join(", ")
                )
            },
        ];
        if self.review.decision.as_deref() == Some("REVIEW_REQUIRED") {
            confirm.push(
                "GitHub still asks for an approving review. It refuses the merge until then, unless you may bypass that \
                 rule."
                    .to_owned(),
            );
        } else if self.review.merge_state.as_deref() == Some("BLOCKED") && self.blockers.is_empty()
        {
            confirm.push(
                "GitHub reports that a branch rule blocks this merge, but not which one. Look at the merge box on the PR \
                 page."
                    .to_owned(),
            );
        }
        confirm
    }

    /// The merge command, locked to the head commit that passed.
    fn merge_command(&self) -> Option<String> {
        (self.verdict() == Verdict::Passed).then(|| {
            format!(
                "gh pr merge {} --{} --match-head-commit {}",
                self.review.url, self.method, self.review.head
            )
        })
    }

    const fn recovery(&self) -> &'static [&'static str] {
        if self.is_stale { &RECOVERY } else { &[] }
    }

    fn outcome(&self, as_json: bool) -> Outcome {
        let text = if as_json {
            plain_json(&self.to_json())
        } else {
            self.describe()
        };
        let mut err = String::new();
        if !find_pinned_cache_matches(&text).is_ok_and(|found| found.is_empty()) {
            let _ = writeln!(err, "{TOOL}: {SAVE_AS_LOG}");
        }
        for error in &self.errors {
            let _ = writeln!(err, "{TOOL}: could not run: {error}");
        }
        Outcome::printed(text + "\n")
            .with_code(self.verdict().exit_code())
            .with_err(err)
    }

    fn to_json(&self) -> Value {
        let errors: Vec<&str> = self.errors.iter().map(FixedError::message).collect();
        json!({
            "result": self.verdict().as_str(), "pr": self.review.url, "head": self.review.head,
            "blockers": self.blockers, "errors": errors, "next_steps": self.next_steps(),
            "recovery_steps": self.recovery(), "notes": self.notes, "checks_seen": self.review.checks,
            "confirm": self.confirm(), "merge_command": self.merge_command(),
            "review_check": "bundled", "repo_check": self.repo_check.as_str(),
            "review": self.review.to_json(), "drift": self.drift.as_ref().map(DriftReport::to_json),
        })
    }

    fn describe(&self) -> String {
        let mut out = format!(
            "== Review check ==\n{}\n\n== Drift check ==\n",
            self.review.reading().trim_end()
        );
        match &self.drift {
            None => out.push_str("could not run\n"),
            Some(drift) if drift.has_drift() => {
                let _ = writeln!(out, "{}", drift.describe(false));
            }
            Some(drift) => {
                // The path of the loaded root is left out. Saved in a run folder, it would fail the next drift check.
                let host = drift.loaded.host.as_str();
                let version = drift.loaded.version.as_deref().unwrap_or(host);
                let _ = writeln!(out, "ok: loaded={version}");
            }
        }
        for note in &self.notes {
            let _ = writeln!(out, "{note}");
        }
        if self.is_stale {
            out.push_str("Recovery steps:\n");
        }
        for (at, step) in self.recovery().iter().enumerate() {
            let _ = writeln!(out, "{}. {step}", at + 1);
        }
        let verdict = self.verdict().as_str().to_uppercase();
        let _ = writeln!(out, "\n== Merge gate: {verdict} ==");
        for error in &self.errors {
            let _ = writeln!(out, "- could not run: {error}");
        }
        for blocker in &self.blockers {
            let _ = writeln!(out, "- blocked: {blocker}");
        }
        let steps = self.next_steps();
        if !steps.is_empty() {
            out.push_str("Next:\n");
        }
        for step in steps {
            let _ = writeln!(out, "- {step}");
        }
        out.push_str("A script can't judge these. Confirm each one before you merge:");
        for item in self.confirm() {
            let _ = write!(out, "\n- {item}");
        }
        if let Some(command) = self.merge_command() {
            let _ = write!(
                out,
                "\nHead commit that passed:\n{}\nMerge command (this tool did not run it):\n{command}",
                self.review.head
            );
        }
        out
    }
}
