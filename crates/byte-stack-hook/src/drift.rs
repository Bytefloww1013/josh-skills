//! The plugin-drift guard.
//!
//! - A session that runs an old copy of the plugin gets one warning for each newer version.
//! - A tool must not write the path of one plugin version into a script, because the next update removes that folder.
//!
//! `BYTE_STACK_ALLOW_PINNED_PATHS=1` allows a deliberate pin.

use std::collections::BTreeSet;
use std::fmt::Write as _;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use byte_stack_core::assets::{
    Hosts, InstallRecord, VersionKey, byte_stack_pins, cache_path_components, collect_skill_hashes,
    diff_hashes, effective_claude_install, manifest_version, plugin_source_dir, version_sort_key,
};
use byte_stack_core::fs_safe::{is_under, resolve_lenient, write_json_atomic};
use byte_stack_core::hook::{Event, HookOutput};
use byte_stack_core::proc::{Call, EnvMap, Runner};
use byte_stack_core::safety::SafeLabel;
use byte_stack_core::shell::{
    Arg, ArgKind, Input, ShellAnalysis, SimpleCommand, Stage, pipelines, sed_in_place,
    sed_written_text,
};
use serde_json::{Value, json};

use crate::Context;
use crate::clock::{modified, now};
use crate::command::Command;
use crate::settings::{read_json, text};

const CHECK: &str =
    r#"sh "${CLAUDE_PLUGIN_ROOT}/skills/bmode/bin/launch.sh" byte-stack assets check"#;

const HOW_TO_FIX: &str = "Resolve bmode assets with `byte-stack assets` instead of pinning a cache version directory, or set \
    BYTE_STACK_ALLOW_PINNED_PATHS=1 for a deliberate pin.";

const SCRIPT_EXTENSIONS: [&str; 20] = [
    "sh", "bash", "zsh", "ksh", "fish", "py", "js", "mjs", "cjs", "ts", "mts", "cts", "rb", "pl",
    "ps1", "bat", "cmd", "awk", "sed", "mk",
];
const SCRIPT_NAMES: [&str; 4] = ["Makefile", "makefile", "Justfile", "justfile"];

/// Targets that keep nothing.
const NULL_TARGETS: [&str; 4] = ["/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"];
const INTERPRETERS: [&str; 5] = ["python", "python3", "node", "ruby", "perl"];

/// The hidden first argument that makes the program ask the marketplace for its newest version.
pub(crate) const REFRESH: &str = "--refresh-marketplace";

/// How long the question may take. Nothing waits for it.
const FETCH_TIMEOUT: Duration = Duration::from_secs(60);

/// After this many seconds a lock belongs to a program that died.
const LOCK_FOR: f64 = 600.0;

/// How long the state of an ended session stays, in seconds.
const STATE_FOR: f64 = 3.0 * 86_400.0;

/// The most changed files that a warning names.
const SHOWN_FILES: usize = 12;

/// Runs the guard for one event.
pub(crate) fn run(context: &Context<'_>, command: Option<&Command<'_>>) -> HookOutput {
    match context.input.event {
        Event::SessionStart { .. } | Event::UserPromptSubmit => {
            let session = Session::new(context);
            let warnings = [session.changed_install(), session.newer_release()];
            HookOutput {
                plain_stdout: warnings.into_iter().flatten().collect(),
                ..HookOutput::default()
            }
        }
        Event::PreInvocation => Session::new(context)
            .older_than_another_host()
            .map(HookOutput::context)
            .unwrap_or_default(),
        Event::PreToolUse if text(context.env, "BYTE_STACK_ALLOW_PINNED_PATHS") != "1" => {
            match command {
                Some(command) => check_command(context, command),
                None => check_edit(context),
            }
        }
        _ => HookOutput::default(),
    }
}

/// Makes a name from a file or a command safe to print.
fn shown(name: &str) -> String {
    SafeLabel::new(name).map_or_else(|| "unknown".to_owned(), |name| name.as_str().to_owned())
}

fn version_in(path: &Path) -> Option<String> {
    cache_path_components(path).map(|(_, _, version)| version)
}

fn hosts(context: &Context<'_>) -> Hosts {
    Hosts::new(context.runner, context.env, Some(&project(context)))
}

/// Returns the project that selects the Claude Code install.
fn project(context: &Context<'_>) -> PathBuf {
    context.project_dir().unwrap_or_else(|| context.cwd())
}

fn effective(records: &[InstallRecord], project: &Path) -> Option<InstallRecord> {
    effective_claude_install(records, Some(project)).cloned()
}

fn installed_version(record: &InstallRecord) -> String {
    let version = record
        .version
        .clone()
        .or_else(|| version_in(&record.plugin_root));
    shown(&version.unwrap_or_default())
}

/// Returns a version made of numbers as a key that sorts. A commit has no order.
fn numeric(version: &str) -> Option<VersionKey> {
    let key = version_sort_key(version);
    matches!(key, VersionKey::Numeric(..)).then_some(key)
}

/// Returns the newest of `versions` that is newer than `loaded`.
fn newest_after(loaded: &str, versions: impl IntoIterator<Item = String>) -> Option<String> {
    let loaded = numeric(loaded)?;
    let newer = versions
        .into_iter()
        .filter_map(|version| Some((numeric(&version)?, version)));
    newer
        .filter(|(key, _)| *key > loaded)
        .max_by(|a, b| a.0.cmp(&b.0))
        .map(|(_, version)| version)
}

/// The warnings about the plugin copy that the session loaded.
struct Session<'a> {
    context: &'a Context<'a>,
    hosts: Hosts,
    loaded: Option<PathBuf>,
}

impl<'a> Session<'a> {
    fn new(context: &'a Context<'a>) -> Self {
        Self {
            context,
            hosts: hosts(context),
            loaded: context.input.plugin_root.clone(),
        }
    }

    fn warned(&self) -> Warned {
        let id = self
            .context
            .input
            .session_id
            .as_deref()
            .unwrap_or("unknown");
        Warned::load(&state_folder(&self.hosts), id)
    }

    /// Warns when another copy is installed now than the session loaded.
    fn changed_install(&self) -> Option<String> {
        let loaded = self.loaded.as_deref()?;
        let plugins = self.hosts.claude_config_dir().join("plugins");
        if cache_path_components(loaded).is_none() && !is_under(loaded, &plugins) {
            return None; // a source checkout
        }
        let records = self
            .hosts
            .discover_claude_installs("byte-stack", false)
            .ok()?;
        let current = effective(&records, &project(self.context))?;
        let is_orphaned = loaded.join(".orphaned_at").exists();
        if !is_orphaned && resolve_lenient(loaded) == resolve_lenient(&current.plugin_root) {
            return None;
        }
        // The mark comes before the hashes, so that a repeated prompt costs one read of the registry.
        let version = installed_version(&current);
        let mut warned = self.warned();
        if !warned.add(format!("{version}:{}", current.plugin_root.display())) {
            return None;
        }
        let diff = diff_hashes(
            &collect_skill_hashes(&loaded.join("skills/bmode")).ok()?,
            &collect_skill_hashes(&current.skill_root).ok()?,
        );
        warned.save();
        let files: Vec<String> = [
            ("changed", &diff.changed),
            ("added", &diff.added),
            ("removed", &diff.removed),
        ]
        .into_iter()
        .flat_map(|(kind, files)| {
            files
                .iter()
                .map(move |file| format!("{kind}:{}", shown(file)))
        })
        .collect();
        if files.is_empty() && !is_orphaned {
            return None;
        }
        let mut list = files
            .iter()
            .take(SHOWN_FILES)
            .cloned()
            .collect::<Vec<_>>()
            .join(", ");
        if files.len() > SHOWN_FILES {
            let _ = write!(list, ", and {} more", files.len() - SHOWN_FILES);
        }
        if files.is_empty() {
            "none (loaded root marked .orphaned_at)".clone_into(&mut list);
        }
        Some(format!(
            "byte-stack plugin drift detected: loaded version {}, installed version {version}. Changed bmode files: \
             {list}. Before the next merge or issue boundary, run: {CHECK} (add --manifest <manifest> if recorded), \
             re-read each changed file from the new install root (or run /reload-plugins), apply any new gate, and from \
             then on run record, resolve and check with the new root's bin/launch.sh.",
            shown(&version_in(loaded).unwrap_or_default())
        ))
    }

    /// Warns when the marketplace offers a newer version than the session loaded.
    fn newer_release(&self) -> Option<String> {
        let root = self.loaded.as_deref()?;
        let (marketplace, plugin, _) = cache_path_components(root)?;
        // Both names go into commands that the user runs.
        let (market, plugin) = (SafeLabel::new(&marketplace)?, SafeLabel::new(&plugin)?);
        let loaded = manifest_version(root)?;
        numeric(&loaded)?;
        let clone = marketplace_clone(&self.hosts, &marketplace);
        let source = clone.join(plugin_source_dir(&clone, plugin.as_str())?);
        let offered = [
            manifest_version(&source),
            self.remote_version(&clone, market.as_str(), plugin.as_str()),
        ];
        let latest = newest_after(&loaded, offered.into_iter().flatten())?;
        let mut warned = self.warned();
        if !warned.add(format!("outdated:{latest}")) {
            return None;
        }
        warned.save();
        let records = self
            .hosts
            .discover_claude_installs("byte-stack", false)
            .unwrap_or_default();
        let scope = effective(&records, &project(self.context)).and_then(|record| record.scope);
        let scope = scope.map_or_else(|| "user".to_owned(), |scope| shown(&scope));
        let (market, plugin) = (market.as_str(), plugin.as_str());
        Some(format!(
            "byte-stack is out of date: this session loaded {plugin} {}, but the {market} marketplace offers {}. The old \
             copy's hooks and skills keep running until you update. Run `claude plugin marketplace update {market}` and \
             `claude plugin update {plugin}@{market} --scope {scope}` (from the project folder for a project scope), then \
             restart the session. Refresh other harness copies too (for example Antigravity's with `agy plugin install`).",
            shown(&loaded),
            shown(&latest)
        ))
    }

    /// Returns the newest version that the marketplace's own repository had at the last check.
    ///
    /// A check that is due runs in another process, because a fetch takes far longer than a hook may. Its answer reaches
    /// a later event.
    fn remote_version(&self, clone: &Path, marketplace: &str, plugin: &str) -> Option<String> {
        let hours = text(self.context.env, "BYTE_STACK_UPDATE_CHECK_HOURS")
            .parse()
            .unwrap_or(24.0);
        if hours <= 0.0 || !clone.join(".git").exists() {
            return None;
        }
        let known = read_json(&latest_file(&self.hosts, marketplace)).unwrap_or_default();
        let age = now() - known["checked"].as_f64().unwrap_or(0.0);
        if age >= hours * 3600.0
            && let Some(exe) = self.context.exe
            && let Some(lock) = RefreshLock::take(&self.hosts, marketplace)
        {
            let args = [REFRESH, marketplace, plugin];
            let call = Call::new(
                exe.to_string_lossy(),
                args,
                self.context.env.clone(),
                FETCH_TIMEOUT,
            );
            if self.context.runner.spawn_detached(&call).is_ok() {
                lock.hand_over();
            }
        }
        known["version"].as_str().map(str::to_owned)
    }

    /// Warns an Antigravity conversation once when another copy on this machine is newer than its own.
    ///
    /// Antigravity has no session start. It calls this before each request to the model, so the first one decides.
    fn older_than_another_host(&self) -> Option<String> {
        self.context.input.session_id.as_ref()?;
        let mut warned = self.warned();
        if !warned.add("compared-hosts".to_owned()) {
            return None;
        }
        warned.save();
        let loaded = manifest_version(self.loaded.as_deref()?)?;
        let versions = all_installs(&self.hosts)
            .into_iter()
            .filter_map(|record| record.version);
        let latest = newest_after(&loaded, versions)?;
        Some(format!(
            "byte-stack is out of date: this conversation loaded version {}, but another install on this machine has {}. \
             The old copy's hooks and skills keep running until you refresh it: install the plugin again with `agy plugin \
             install` (T3 Code gives each Antigravity account its own copy), then start a new conversation.",
            shown(&loaded),
            shown(&latest)
        ))
    }
}

/// Finds the plugin in every host. A host whose list can't be read has none.
fn all_installs(hosts: &Hosts) -> Vec<InstallRecord> {
    [
        hosts.discover_claude_installs("byte-stack", false),
        hosts.discover_codex_installs("byte-stack"),
        hosts.discover_antigravity_installs("byte-stack"),
    ]
    .into_iter()
    .flat_map(Result::unwrap_or_default)
    .collect()
}

fn state_folder(hosts: &Hosts) -> PathBuf {
    hosts.claude_config_dir().join("plugin-drift-state")
}

fn marketplace_clone(hosts: &Hosts, marketplace: &str) -> PathBuf {
    hosts
        .claude_config_dir()
        .join("plugins/marketplaces")
        .join(marketplace)
}

fn latest_file(hosts: &Hosts, marketplace: &str) -> PathBuf {
    state_folder(hosts).join(format!("latest-{}.json", crate::file_safe(marketplace)))
}

/// What a session has heard already.
struct Warned {
    file: PathBuf,
    keys: Vec<String>,
}

impl Warned {
    fn load(folder: &Path, session: &str) -> Self {
        let name: String = crate::file_safe(session).chars().take(64).collect();
        let file = folder.join(format!("{name}.json"));
        let known = read_json(&file).unwrap_or_default();
        let keys = known["warned"].as_array().into_iter().flatten();
        Self {
            keys: keys
                .filter_map(|key| key.as_str().map(str::to_owned))
                .collect(),
            file,
        }
    }

    /// Adds a warning. Returns `false` when the session has it already.
    fn add(&mut self, key: String) -> bool {
        let is_new = !self.keys.contains(&key);
        if is_new {
            self.keys.push(key);
        }
        is_new
    }

    /// Writes the list, and removes those of ended sessions.
    fn save(&self) {
        // A list that can't be written only means that the warning comes again.
        let _ = write_json_atomic(&self.file, &json!({"warned": self.keys}));
        let Some(folder) = self.file.parent() else {
            return;
        };
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            let path = entry.path();
            if path.extension().is_some_and(|name| name == "json")
                && modified(&path).is_some_and(|at| at < now() - STATE_FOR)
            {
                let _ = fs::remove_file(path);
            }
        }
    }
}

/// The right to ask a marketplace for its newest version. Dropping it gives the right back.
struct RefreshLock {
    file: Option<PathBuf>,
}

impl RefreshLock {
    fn take(hosts: &Hosts, marketplace: &str) -> Option<Self> {
        let file = latest_file(hosts, marketplace).with_extension("lock");
        fs::create_dir_all(file.parent()?).ok()?;
        if modified(&file).is_some_and(|at| at < now() - LOCK_FOR) {
            let _ = fs::remove_file(&file);
        }
        fs::File::create_new(&file).ok()?;
        Some(Self { file: Some(file) })
    }

    /// Leaves the lock to the process that does the work.
    fn hand_over(mut self) {
        self.file = None;
    }
}

impl Drop for RefreshLock {
    fn drop(&mut self) {
        if let Some(file) = &self.file {
            let _ = fs::remove_file(file);
        }
    }
}

/// Asks a marketplace's own repository for the newest version of a plugin, and keeps the answer for the next event.
///
/// A failed question also counts as asked, so that a machine without a network does not repeat it all day.
pub(crate) fn refresh(runner: &Runner, env: &EnvMap, marketplace: &str, plugin: &str) {
    // A name with a separator could lead out of the folder of clones.
    if SafeLabel::new(marketplace).is_none()
        || marketplace.contains('/')
        || marketplace.starts_with('.')
    {
        return;
    }
    let hosts = Hosts::new(runner, env, None);
    let clone = marketplace_clone(&hosts, marketplace);
    let version = || {
        let git = hosts.git().with_timeout(FETCH_TIMEOUT);
        let source = plugin_source_dir(&clone, plugin)?;
        let source = source
            .strip_prefix(&clone)
            .unwrap_or(&source)
            .to_str()?
            .to_owned();
        git.fetch(&clone, "origin", "HEAD").ok()?;
        let manifest = git
            .show(
                &clone,
                &format!("FETCH_HEAD:{source}/.claude-plugin/plugin.json"),
            )
            .ok()?;
        let manifest: Value = serde_json::from_str(&manifest).ok()?;
        manifest["version"].as_str().map(str::to_owned)
    };
    let file = latest_file(&hosts, marketplace);
    // Without the file, the next event asks again.
    let _ = write_json_atomic(&file, &json!({"version": version(), "checked": now()}));
    drop(RefreshLock {
        file: Some(file.with_extension("lock")),
    });
}

/// A version in the path of a plugin cache.
struct Pins(Vec<(String, bool)>);

impl Pins {
    /// Looks for pinned paths. A text that can't be read to its end counts as a match of unclear origin.
    fn find(hosts: &Hosts, text: &str) -> Self {
        Self(byte_stack_pins(hosts, text).unwrap_or_else(|_| vec![("unknown".to_owned(), false)]))
    }

    const fn any(&self) -> bool {
        !self.0.is_empty()
    }

    /// Reports a path into a cache on this machine, and not in a URL or on another host.
    fn has_local(&self) -> bool {
        self.0.iter().any(|(_, is_local)| *is_local)
    }
}

/// Checks the text that a tool puts into a file.
fn check_edit(context: &Context<'_>) -> HookOutput {
    let input = &context.input.tool_input;
    let one = |name: &str| input.get(name).and_then(Value::as_str).map(str::to_owned);
    let each = |list: &str, name: &str| {
        let parts = input
            .get(list)?
            .as_array()?
            .iter()
            .map(|part| part[name].as_str());
        parts
            .collect::<Option<Vec<_>>>()
            .map(|parts| parts.join("\n"))
    };
    let written = match context.input.tool_name.as_deref() {
        Some("Write") => one("content"),
        Some("Edit") => one("new_string"),
        Some("MultiEdit") => each("edits", "new_string"),
        // Antigravity's names.
        Some("write_to_file") => one("CodeContent"),
        Some("replace_file_content") => one("ReplacementContent"),
        Some("multi_replace_file_content") => each("ReplacementChunks", "ReplacementContent"),
        _ => None,
    };
    let (Some(written), Some(file)) = (written, context.input.tool_file_path()) else {
        return HookOutput::default();
    };
    let pins = Pins::find(&hosts(context), &written);
    if !pins.any() {
        HookOutput::default()
    } else if pins.has_local() && is_script(file, &written) {
        HookOutput::denial(format!(
            "Blocked writing a versioned byte-stack plugin cache path into a script file. {HOW_TO_FIX}"
        ))
    } else {
        HookOutput::context(
            "Warning: this edit includes a versioned byte-stack plugin cache path. Pinned cache paths go stale across \
             plugin updates; prefer `byte-stack assets` or a <version> placeholder (set BYTE_STACK_ALLOW_PINNED_PATHS=1 to silence \
             deliberate pins).",
        )
    }
}

fn is_script(file: &Path, written: &str) -> bool {
    let name = file
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default();
    match file.extension().and_then(|extension| extension.to_str()) {
        Some(extension) => SCRIPT_EXTENSIONS.contains(&extension.to_lowercase().as_str()),
        None => SCRIPT_NAMES.contains(&name) || written.trim_start().starts_with("#!"),
    }
}

/// Checks a shell command. Reading a cached file is always fine.
fn check_command(context: &Context<'_>, command: &Command<'_>) -> HookOutput {
    // The raw text can hide a path behind quotes or a line continuation, so the words that the shell sees count too.
    let mut all = vec![command.text.to_owned()];
    for one in command
        .analysis()
        .iter()
        .flat_map(|analysis| &analysis.commands)
    {
        all.push(stage_text(one));
    }
    if !all.iter().any(|text| text.contains("plugins")) {
        return HookOutput::default();
    }
    let hosts = hosts(context);
    let mut versions: Vec<String> = Vec::new();
    for (version, _) in all.iter().flat_map(|text| Pins::find(&hosts, text).0) {
        if !versions.contains(&version) {
            versions.push(version);
        }
    }
    if versions.is_empty() {
        return HookOutput::default();
    }
    let verdict = classify(&hosts, command);
    if verdict == Verdict::Deny {
        return HookOutput::denial(format!(
            "Blocked a shell command that writes a versioned byte-stack plugin cache path into a file. {HOW_TO_FIX}"
        ));
    }
    let mut notes = Vec::new();
    if verdict == Verdict::Warn {
        notes.push(format!(
            "Warning: this command may write a versioned byte-stack plugin cache path into a file; resolve assets with \
             `byte-stack assets` instead. `{CHECK} --scan <run dir>` will reject the pin."
        ));
    }
    notes.extend(stale_note(context, &hosts, &versions));
    if notes.is_empty() {
        HookOutput::default()
    } else {
        HookOutput::context(notes.join(" "))
    }
}

/// Warns about a version that no host has installed.
fn stale_note(context: &Context<'_>, hosts: &Hosts, versions: &[String]) -> Option<String> {
    let records = all_installs(hosts);
    let current: BTreeSet<String> = records
        .iter()
        .filter_map(|record| {
            record
                .version
                .clone()
                .or_else(|| version_in(&record.plugin_root))
        })
        .collect();
    let orphaned = context
        .input
        .plugin_root
        .as_deref()
        .filter(|root| root.join(".orphaned_at").exists())
        .and_then(version_in);
    let stale: Vec<String> = versions
        .iter()
        .filter(|version| {
            (!current.is_empty() && !current.contains(*version))
                || orphaned.as_ref() == Some(version)
        })
        .map(|version| shown(version))
        .collect();
    if stale.is_empty() {
        return None;
    }
    let installed = effective(&records, &project(context));
    Some(format!(
        "Warning: command references stale byte-stack version {} (installed version: {}). Run {CHECK} and re-read changed \
         files before the next merge or issue boundary.",
        stale.join(", "),
        installed
            .as_ref()
            .map_or_else(|| "newer".to_owned(), installed_version)
    ))
}

/// What a command does with a pinned path.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Verdict {
    /// It only reads it.
    Silent,
    /// It may write it into a file.
    Warn,
    /// It writes this very text into a file.
    Deny,
}

fn classify(hosts: &Hosts, command: &Command<'_>) -> Verdict {
    let (Some(tokens), Some(analysis)) = (command.tokens(), command.analysis()) else {
        return Verdict::Warn;
    };
    let unread = if analysis.complete {
        Verdict::Silent
    } else {
        Verdict::Warn
    };
    let commands = analysis
        .commands
        .iter()
        .map(|one| classify_command(hosts, one));
    let pipes = pipelines(tokens);
    let pipes = pipes.iter().map(|stages| classify_pipe(hosts, stages));
    commands
        .chain(pipes)
        .chain([classify_printed(hosts, analysis)])
        .fold(unread, Ord::max)
}

/// Returns the files that a command's standard output goes to.
fn kept_outs(command: &SimpleCommand) -> Vec<String> {
    command
        .redirects
        .iter()
        .filter(|redirect| redirect.writes() && redirect.fd.is_none_or(|fd| fd == 1))
        .map(|redirect| redirect.target.text())
        .filter(|target| !NULL_TARGETS.contains(&target.as_str()))
        .collect()
}

/// Reports a command that can put what it names or reads into a file.
fn may_write(command: &SimpleCommand) -> bool {
    let name = program(command.name());
    !kept_outs(command).is_empty()
        || (name == "sed" && sed_in_place(command.args()))
        || ["tee", "dd"].contains(&name)
        || (INTERPRETERS.contains(&name) && stage_text(command).to_lowercase().contains("write"))
}

/// Returns what to do when a text goes into a file: refuse a path on this machine, and warn about any other one.
fn judge(hosts: &Hosts, text: &str) -> Verdict {
    let pins = Pins::find(hosts, text);
    if pins.has_local() {
        Verdict::Deny
    } else if pins.any() {
        Verdict::Warn
    } else {
        Verdict::Silent
    }
}

/// Returns the known words of an `echo` or a `printf`, whatever its format does with them.
fn printed_words(command: &SimpleCommand) -> String {
    let words: Vec<String> = command.args().iter().map(known_part).collect();
    words.join(" ")
}

/// Checks for a pinned path that an `echo`, a `printf` or a `cat` sends through a pipe into a file.
///
/// The words have their variables filled in here, unlike in [`classify_pipe`].
fn classify_printed(hosts: &Hosts, analysis: &ShellAnalysis) -> Verdict {
    let mut verdict = Verdict::Silent;
    for stages in &analysis.pipes {
        let mut carried = Verdict::Silent;
        for stage in stages {
            let mut passed = Verdict::Silent;
            for command in &analysis.commands[stage.clone()] {
                let read = match &command.input {
                    Input::Text(text) => judge(hosts, text),
                    Input::Unknown => carried,
                    Input::Inherited => Verdict::Silent,
                };
                let is_kept = !kept_outs(command).is_empty();
                let args = command.args();
                let (output, keeps) = match program(command.name()) {
                    "echo" | "printf" => (judge(hosts, &printed_words(command)), is_kept),
                    "cat" if args.iter().all(is_flag) => (read, is_kept),
                    "tee" => (read, is_kept || args.iter().any(is_kept_target)),
                    _ => {
                        // It can change the text on the way.
                        if may_write(command) {
                            verdict = verdict.max(read.min(Verdict::Warn));
                        }
                        continue;
                    }
                };
                if keeps {
                    verdict = verdict.max(output);
                }
                if !is_kept {
                    passed = passed.max(output);
                }
            }
            carried = passed;
        }
    }
    verdict
}

fn classify_command(hosts: &Hosts, command: &SimpleCommand) -> Verdict {
    let name = program(command.name());
    let args = command.args();
    let is_kept = !kept_outs(command).is_empty();
    let is_literal_pin = |text: &str| Pins::find(hosts, text).has_local();
    let input = match &command.input {
        Input::Text(text) => text.as_str(),
        Input::Inherited | Input::Unknown => "",
    };
    let is_write = match name {
        "echo" | "printf" => is_kept && is_literal_pin(&printed_words(command)),
        "cat" => is_kept && args.iter().all(is_flag) && is_literal_pin(input),
        "tee" => args.iter().any(is_kept_target) && is_literal_pin(input),
        // A substitution may compute the written text, so only a literal one denies.
        "sed" if sed_in_place(args) => sed_written_text(args)
            .into_iter()
            .flatten()
            .any(|text| !text.contains("$(") && !text.contains('`') && is_literal_pin(&text)),
        _ => false,
    };
    if is_write {
        return Verdict::Deny;
    }
    if may_write(command) && Pins::find(hosts, &stage_text(command)).any() {
        Verdict::Warn
    } else {
        Verdict::Silent
    }
}

/// Checks for a pinned path that goes through a pipe or an unquoted heredoc into a file.
///
/// The analysis has no text for such an input when a substitution or a backslash stands beside the path.
fn classify_pipe(hosts: &Hosts, stages: &[Stage]) -> Verdict {
    let mut verdict = Verdict::Silent;
    let mut carried = String::new();
    for stage in stages {
        let words: Vec<String> = stage
            .words
            .iter()
            .map(byte_stack_core::shell::Word::text)
            .collect();
        let name = program(words.first().map(String::as_str));
        let args = words.get(1..).unwrap_or_default();
        let input = if stage.stdin.is_empty() {
            std::mem::take(&mut carried)
        } else if stage.literal {
            stage.stdin.join("\n")
        } else {
            without_substitutions(&stage.stdin.join("\n"))
        };
        let (output, is_kept) = match name {
            "echo" | "printf" => (
                without_substitutions(&args.join(" ")),
                !stage.outs.is_empty(),
            ),
            "cat" if args.iter().all(|arg| arg.starts_with('-')) => (input, !stage.outs.is_empty()),
            "tee" => {
                let is_file =
                    |arg: &String| !arg.starts_with('-') && !NULL_TARGETS.contains(&arg.as_str());
                (input, args.iter().any(is_file))
            }
            _ => (String::new(), false),
        };
        if is_kept && Pins::find(hosts, &output).has_local() {
            return Verdict::Deny;
        }
        if is_kept && Pins::find(hosts, &stage.stdin.join("\n")).any() {
            verdict = Verdict::Warn; // the path stands inside a substitution
        }
        carried = output;
    }
    verdict
}

fn program(name: Option<&str>) -> &str {
    let name = name.unwrap_or_default();
    name.rsplit_once('/').map_or(name, |(_, name)| name)
}

fn is_flag(arg: &Arg) -> bool {
    arg.text.starts_with('-')
}

fn is_kept_target(arg: &Arg) -> bool {
    !is_flag(arg) && !NULL_TARGETS.contains(&arg.text.as_str())
}

/// Returns everything that a command names or reads, one word on a line.
fn stage_text(command: &SimpleCommand) -> String {
    let mut all: Vec<String> = command.argv.iter().map(|arg| arg.text.clone()).collect();
    all.extend(
        command
            .redirects
            .iter()
            .map(|redirect| redirect.target.text()),
    );
    if let Input::Text(text) = &command.input {
        all.push(text.clone());
    }
    all.join("\n")
}

fn known_part(arg: &Arg) -> String {
    match arg.kind {
        ArgKind::Literal => arg.text.clone(),
        ArgKind::File(_) | ArgKind::Computed => without_substitutions(&arg.text),
    }
}

/// Leaves out each `$(...)` and backquoted command. The shell writes their output, and not their text.
fn without_substitutions(text: &str) -> String {
    let mut kept = String::new();
    let mut depth = 0_usize;
    let mut is_backquoted = false;
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '`' => is_backquoted = !is_backquoted,
            _ if is_backquoted => {}
            '$' if chars.peek() == Some(&'(') => {
                chars.next();
                depth += 1;
            }
            '(' if depth > 0 => depth += 1,
            ')' if depth > 0 => depth -= 1,
            _ if depth > 0 => {}
            c => kept.push(c),
        }
    }
    kept
}
