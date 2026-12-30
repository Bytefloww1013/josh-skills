//! `tests` runs the tests before a change. `apply` deletes the approved files. `settle` runs the tests again, and puts
//! everything back when a test newly fails.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::num::NonZero;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;

use byte_stack_core::fs_safe::{checked, write_json_atomic};
use byte_stack_core::git::clean_git_env;
use byte_stack_core::proc::{Call, EnvMap, Guard};

use super::judgment::has_quote;
use super::markdown::REMOVED;
use super::plan::{NO_TESTS, test_modules};
use super::report::{self, Ended, TestLog, ran_tests};
use super::state::{Applied, Finding, Phase, Plan, Verdict, report_findings, require};
use super::{Done, PLUGIN_DIR, Plugin, plain_parts, run_dir, write_text};
use crate::context::Context;

/// The time limit of one test module. The slowest one takes about a minute, and a module that hangs has to end.
const TEST_TIMEOUT: Duration = Duration::from_secs(30 * 60);

/// The most test modules that run at the same time, and never more than there are cores.
///
/// Each module starts Git and Python processes of its own, so more jobs than this only add load. `MAX_JOBS` in
/// `scripts/verify.sh` is the same limit for the same modules.
const MAX_TEST_JOBS: usize = 12;

const IN_PROGRESS: &str = "a Git operation is in progress; finish or abort it first";

/// An audit of the source checkout, which `apply` and `settle` can change.
struct Audit<'a> {
    context: &'a Context,
    plugin: &'a Plugin,
    repo: PathBuf,
    folder: PathBuf,
    findings: Vec<Finding>,
}

impl<'a> Audit<'a> {
    /// `command` and `verb` name the step in a message.
    fn open(
        context: &'a Context,
        plugin: &'a Plugin,
        args: &[String],
        (command, verb): (&str, &str),
    ) -> Done<Self> {
        let (folder, plan) = planned(context, args, command)?;
        let findings = require(&folder, "findings.json", report_findings)?;
        let repo = source_repo(context, plugin, &plan, verb)?;
        Ok(Self {
            context,
            plugin,
            repo,
            folder,
            findings,
        })
    }

    fn state_path(&self) -> PathBuf {
        self.folder.join("apply.json")
    }

    /// Records the state, and writes the report from it.
    fn save(&self, state: &Applied) -> Done {
        write_json_atomic(&self.state_path(), &state.json())?;
        report::write(self.plugin, &self.folder)
    }

    fn before(&self) -> Done<TestLog> {
        let log = TestLog::read(&self.folder.join("tests-before.log"))?;
        log.ok_or("tests-before.log is missing".into())
    }

    /// Lists the plugin's changed and untracked files, relative to the plugin.
    fn changed(&self) -> Done<Vec<String>> {
        let scope = Path::new(PLUGIN_DIR);
        let entries = self
            .context
            .git()
            .status_porcelain_z(&self.repo, Some(scope), true)?;
        let paths: BTreeSet<String> = entries
            .iter()
            .flat_map(|entry| entry.paths_below(scope))
            .map(|path| path.to_string_lossy().into_owned())
            .collect();
        Ok(paths.into_iter().collect())
    }

    /// Puts the plugin back to `HEAD`, and records how that went in `state`.
    ///
    /// This is safe only because `apply` refuses to start while the plugin has uncommitted or untracked files.
    fn restore(&self, state: &mut Applied, cause: &str) {
        let restored = self
            .context
            .git()
            .restore_paths(&self.repo, Path::new(PLUGIN_DIR));
        state.residual_paths = self
            .changed()
            .unwrap_or_else(|_refusal| vec![PLUGIN_DIR.to_owned()]);
        state.reverted = restored.is_ok() && state.residual_paths.is_empty();
        state.revert_failed = !state.reverted;
        if state.reverted {
            state.phase = Phase::Settled;
            state.reason = format!("reverted: {cause}");
        } else {
            let residual = if state.residual_paths.is_empty() {
                "unknown".to_owned()
            } else {
                state.residual_paths.join(", ")
            };
            state.phase = Phase::RevertFailed;
            state.reason = format!("revert failed: {cause}; residual: {residual}");
        }
        let ids = state.applied_ids.iter().chain(&state.failed_ids);
        state.outcomes = ids
            .map(|id| {
                let reason = state.reason.clone();
                (id.clone(), verdict("keep", reason))
            })
            .collect();
    }

    /// Checks every file that the findings remove, and returns them by their path in the plugin.
    fn targets(&self, removals: &[&Finding]) -> Done<BTreeMap<String, PathBuf>> {
        let tracked: BTreeSet<PathBuf> = self
            .context
            .git()
            .ls_files_s_z(&self.repo)?
            .into_iter()
            .filter(|(mode, _)| matches!(mode.as_str(), "100644" | "100755"))
            .map(|(_, path)| path)
            .collect();
        let snapshot = self.folder.join("plugin");
        let mut targets = BTreeMap::new();
        for finding in removals {
            let path = &finding.path;
            let parts = plain_parts(path).ok_or("invalid removal target path")?;
            let live = checked(&self.plugin.root, &parts)
                .map_err(|_error| "removal target path must not be a symlink")?;
            let meta = live
                .symlink_metadata()
                .map_err(|_error| "removal target file is missing")?;
            if !meta.is_file() {
                return Err("removal target must be a regular file".into());
            }
            if !tracked.contains(&Path::new(PLUGIN_DIR).join(path)) {
                return Err("removal target must be a tracked regular file".into());
            }
            // The findings are about the snapshot. A later commit can have given the file another content.
            let audited = checked(&snapshot, &parts).ok();
            let audited = audited.and_then(|file| fs::read(file).ok());
            if audited.is_none() || audited != fs::read(&live).ok() {
                return Err("removal target changed since the audit; plan a new one".into());
            }
            if finding.evidence == "judgment"
                && !has_quote(&snapshot, path, finding.line, &finding.quote)
            {
                return Err("removal finding has a quote that is not in the snapshot".into());
            }
            targets.insert(path.clone(), live);
        }
        Ok(targets)
    }
}

/// Reads the folder of an audit from the only argument of a command, and the plan in it.
fn planned(context: &Context, args: &[String], command: &str) -> Done<(PathBuf, Plan)> {
    let raw = match args {
        [raw] if !raw.starts_with('-') => raw,
        _ => return Err(format!("usage error: {command} takes one RUN_DIR").into()),
    };
    let folder = run_dir(context, raw)?;
    let plan = require(&folder, "plan.json", Plan::parse)?;
    Ok((folder, plan))
}

/// Finds the source checkout that the plan is about. `verb` names the step in a message.
fn source_repo(context: &Context, plugin: &Plugin, plan: &Plan, verb: &str) -> Done<PathBuf> {
    let repo = plugin.checkout(context).filter(|_| plan.is_source);
    Ok(repo.ok_or(format!("nothing {verb}: the installed copy is read-only"))?)
}

fn verdict(label: &str, reason: impl Into<String>) -> Verdict {
    Verdict {
        label: label.to_owned(),
        reason: reason.into(),
    }
}

/// Runs the test modules before a change, and writes the log that `apply` and `settle` read.
pub(super) fn tests(context: &Context, plugin: &Plugin, args: &[String]) -> Done {
    let (folder, plan) = planned(context, args, "tests")?;
    let repo = source_repo(context, plugin, &plan, "tested")?;
    // A log of the changed plugin would hide a module that the change broke.
    if folder.join("apply.json").symlink_metadata().is_ok() {
        return Err("apply already ran for this RUN_DIR".into());
    }
    let modules = test_modules(context, &repo)
        .filter(|modules| !modules.is_empty())
        .ok_or(NO_TESTS)?;
    let results = run_modules(context, &repo, &modules, &[]);
    write_log(&folder.join("tests-before.log"), &results)?;
    if results.iter().any(|run| run.ended == Ended::CouldNotRun) {
        return Err(format!("tests could not run: {NO_RUNNER}").into());
    }
    Ok(())
}

pub(super) fn apply(context: &Context, plugin: &Plugin, args: &[String]) -> Done {
    let audit = Audit::open(context, plugin, args, ("apply", "applied"))?;
    if audit.state_path().symlink_metadata().is_ok() {
        return Err("apply already ran for this RUN_DIR".into());
    }
    let git = context.git();
    if git.operation_in_progress(&audit.repo)? {
        return Err(IN_PROGRESS.into());
    }
    test_modules(context, &audit.repo)
        .filter(|modules| !modules.is_empty())
        .ok_or(NO_TESTS)?;
    if !audit.before()?.ran {
        return Err("tests could not run: tests before apply did not run".into());
    }
    // `settle` puts the whole plugin back to `HEAD` when a test newly fails, and that would lose these changes.
    if !audit.changed()?.is_empty() {
        return Err("plugins/byte-stack has uncommitted or untracked files".into());
    }
    let removals: Vec<&Finding> = audit
        .findings
        .iter()
        .filter(|finding| finding.is_actionable() && finding.removes_file())
        .collect();
    let targets = audit.targets(&removals)?;
    let mut state = Applied {
        head: git.head_sha(&audit.repo)?,
        patch_paths: targets.keys().cloned().collect(),
        ..Applied::default()
    };
    if removals.is_empty() {
        "no removal targets to apply".clone_into(&mut state.reason);
        return audit.save(&state);
    }
    let ids: Vec<String> = removals.iter().map(|finding| finding.id.clone()).collect();
    if targets.values().try_for_each(fs::remove_file).is_err() {
        state.failed_ids = ids;
        audit.restore(&mut state, "removal delete failed");
        audit.save(&state)?;
        return Err(if state.reverted {
            "removal delete failed"
        } else {
            "removal delete failed; revert failed"
        }
        .into());
    }
    state.applied_ids = ids;
    for finding in removals {
        let (label, patch) = (&finding.removal_label, &finding.patch);
        let label = if label.is_empty() { "candidate" } else { label };
        let outcome = verdict(label, "applied uncommitted; awaiting settle");
        state.outcomes.insert(finding.id.clone(), outcome);
        let shown = if patch.is_empty() {
            &finding.path
        } else {
            patch
        };
        state.applied.push(shown.clone());
    }
    audit.save(&state)
}

pub(super) fn settle(context: &Context, plugin: &Plugin, args: &[String]) -> Done {
    let audit = Audit::open(context, plugin, args, ("settle", "settled"))?;
    if audit.state_path().symlink_metadata().is_err() {
        return Err("RUN_DIR is missing apply state".into());
    }
    let mut state = require(&audit.folder, "apply.json", Applied::parse)?;
    if state.phase == Phase::Settled && !state.revert_failed {
        return Ok(());
    }
    let git = context.git();
    if git.operation_in_progress(&audit.repo)? {
        return Err(IN_PROGRESS.into());
    }
    if git.head_sha(&audit.repo)? != state.head {
        return Err("HEAD changed since apply; settle refused".into());
    }
    if state.revert_failed {
        let reason = std::mem::take(&mut state.reason);
        let cause = reason.strip_prefix("revert failed: ").unwrap_or(&reason);
        let cause = cause.split("; residual: ").next().unwrap_or_default();
        audit.restore(&mut state, cause);
        return audit.save(&state);
    }
    let before = audit.before()?;
    state.refactor_paths = audit.changed()?;
    state
        .refactor_paths
        .retain(|path| !state.patch_paths.contains(path));
    let log = audit.folder.join("tests-after.log");
    match compare(&audit, &before, &log)? {
        Compared::CouldNotRun(why) => {
            state.tests_could_not_run = true;
            audit.restore(&mut state, &format!("tests could not run ({why})"));
        }
        Compared::Ran { failed, .. } if !failed.is_empty() => {
            let cause = format!("newly failing module(s): {}", failed.join(", "));
            state.newly_failed = failed;
            audit.restore(&mut state, &cause);
        }
        Compared::Ran { proven, .. } => {
            state.phase = Phase::Settled;
            state.outcomes = settled(&audit.findings, &state.applied_ids, proven);
        }
    }
    audit.save(&state)
}

/// Labels the removals that stay. Only a file that nothing names, with tests that passed twice, is proven unused.
fn settled(findings: &[Finding], ids: &[String], proven: bool) -> BTreeMap<String, Verdict> {
    ids.iter()
        .map(|id| {
            let is_unreferenced = findings
                .iter()
                .any(|f| f.id == *id && f.removal_label == "unreferenced");
            let verdict = match (is_unreferenced, proven) {
                (true, true) => verdict("removed", REMOVED),
                (true, false) => verdict(
                    "candidate",
                    "no test module ran and passed both before and after",
                ),
                (false, _) => verdict("candidate", ""),
            };
            (id.clone(), verdict)
        })
        .collect()
}

/// The tests after the change, next to those before it.
enum Compared {
    CouldNotRun(&'static str),
    Ran {
        /// The modules that fail now and did not before.
        failed: Vec<String>,
        /// Whether a module passed both times.
        proven: bool,
    },
}

/// Runs the tests, and writes their log.
fn compare(audit: &Audit<'_>, before: &TestLog, log: &Path) -> Done<Compared> {
    let modules = test_modules(audit.context, &audit.repo);
    let blocked = match &modules {
        None => Some("scripts/verify.sh failed"),
        Some(modules) if modules.is_empty() => Some("scripts/verify.sh lists no test modules"),
        Some(_) if !before.ran => Some("tests before apply did not run"),
        Some(_) => None,
    };
    if let Some(why) = blocked {
        write_text(log, &format!("tests could not run: {why}\n"))?;
        return Ok(Compared::CouldNotRun(why));
    }
    let modules = modules.unwrap_or_default();
    let results = run_modules(audit.context, &audit.repo, &modules, &before.failed);
    write_log(log, &results)?;
    if results.iter().any(|run| run.ended == Ended::CouldNotRun) {
        return Ok(Compared::CouldNotRun(NO_RUNNER));
    }
    let (passed, failed): (Vec<_>, Vec<_>) = results
        .into_iter()
        .filter(|run| run.ended != Ended::Passed || ran_tests(&run.output))
        .partition(|run| run.ended == Ended::Passed);
    if passed.is_empty() && failed.is_empty() {
        return Ok(Compared::CouldNotRun("no test module ran"));
    }
    let is_new = |run: &ModuleRun| !before.failed.contains(&run.module);
    let mut newly: Vec<String> = failed
        .into_iter()
        .filter(is_new)
        .map(|run| run.module)
        .collect();
    newly.sort();
    Ok(Compared::Ran {
        failed: newly,
        proven: passed.iter().any(is_new),
    })
}

const NO_RUNNER: &str = "test runner could not start";

/// One run of a test module.
struct ModuleRun {
    module: String,
    ended: Ended,
    output: String,
}

impl ModuleRun {
    fn could_not_run(module: &str) -> Self {
        Self {
            module: module.to_owned(),
            ended: Ended::CouldNotRun,
            output: NO_RUNNER.to_owned(),
        }
    }

    fn log(&self) -> String {
        format!("{}\n{}\n", self.ended.heading(&self.module), self.output)
    }
}

fn write_log(path: &Path, results: &[ModuleRun]) -> Done {
    let text: String = results.iter().map(ModuleRun::log).collect();
    write_text(path, &text)
}

/// Runs the modules at the same time, and returns their results in the order of `modules`.
///
/// Modules can disturb each other, for example by their load. So one that newly fails runs again alone, and that
/// result counts. No module and no temporary file of one is left when this returns or when the program is killed.
fn run_modules(
    context: &Context,
    repo: &Path,
    modules: &[String],
    known: &[String],
) -> Vec<ModuleRun> {
    let mut env = clean_git_env(&context.env);
    let Ok(guard) = Guard::start(&env) else {
        let could_not_run = |module: &String| ModuleRun::could_not_run(module);
        return modules.iter().map(could_not_run).collect();
    };
    let temp = guard.folder();
    env.insert("PYTHONPATH".into(), "tests".into());
    env.insert("TMPDIR".into(), temp.into());
    env.insert("PYTHONPYCACHEPREFIX".into(), temp.join("pycache").into());
    let jobs = thread::available_parallelism().map_or(1, NonZero::get);
    let (next, results) = (AtomicUsize::new(0), Mutex::new(BTreeMap::new()));
    thread::scope(|scope| {
        for _ in 0..jobs.min(MAX_TEST_JOBS).min(modules.len()) {
            scope.spawn(|| {
                loop {
                    let at = next.fetch_add(1, Ordering::Relaxed);
                    let Some(module) = modules.get(at) else {
                        break;
                    };
                    let run = run_module(context, repo, module, &env, &guard);
                    results
                        .lock()
                        .expect("no thread panics while it holds the lock")
                        .insert(at, run);
                }
            });
        }
    });
    let results = results
        .into_inner()
        .expect("no thread panics while it holds the lock");
    results
        .into_values()
        .map(|run| {
            let failed = !matches!(run.ended, Ended::Passed | Ended::CouldNotRun);
            if failed && !known.contains(&run.module) && modules.len() > 1 {
                run_module(context, repo, &run.module, &env, &guard)
            } else {
                run
            }
        })
        .collect()
}

fn run_module(
    context: &Context,
    repo: &Path,
    module: &str,
    env: &EnvMap,
    guard: &Guard,
) -> ModuleRun {
    let args = ["-m", "unittest", module];
    let call = Call::new("python3", args, env.clone(), TEST_TIMEOUT).cwd(repo);
    let (ended, output) = match context.runner.run_guarded(&call, guard) {
        Ok(output) => (
            Ended::from_code(output.code),
            output.stdout_text() + &output.stderr_text(),
        ),
        // The module ran and did not end.
        Err(error) if error.is_timeout() => (Ended::TimedOut, error.fixed().to_string()),
        Err(error) if error.is_missing() => return ModuleRun::could_not_run(module),
        // It printed too much, or the system had no room for it. That is a failure of the module.
        Err(error) => (Ended::Failed(1), error.fixed().to_string()),
    };
    ModuleRun {
        module: module.to_owned(),
        ended,
        output,
    }
}
