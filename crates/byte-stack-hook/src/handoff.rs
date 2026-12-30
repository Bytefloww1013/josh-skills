//! The handoff guard.
//!
//! 35,000 tokens before the automatic compaction, it makes the model write and save a handoff, and it pastes that
//! handoff back after the compaction. The next context so starts with the full picture.
//!
//! | Event | What the guard does |
//! | --- | --- |
//! | `UserPromptSubmit`, `PostToolUse` | Measures the context. At the point, marks the session as pending and says so. |
//! | `PreToolUse` | While pending, allows only work on the handoff. Always limits a `Read` to a part. |
//! | `PostToolUse` | While pending, a complete saved handoff ends the pause. Always cuts a long Bash result. |
//! | `PreCompact` | Puts an automatic compaction off while no handoff is saved, within limits. |
//! | `SessionStart` | After a compaction, pastes the handoff and starts over. |
//!
//! A subagent shares its session's ID but not its context, so its events do nothing here.

use std::fmt::Write as _;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use byte_stack_core::fs_safe::{read_bounded, resolve_lenient, sha256_file};
use byte_stack_core::git::Git;
use byte_stack_core::hook::{Event, HookOutput};

use crate::clock::{file_stamp, file_time, modified, now};
use crate::command::Command;
use crate::output::{cap_bash_result, limit_read};
use crate::settings::{PROJECT_SETTINGS, is_off, number, read_json};
use crate::state::{Lock, ProjectCache, Round, State, Status, folder};
use crate::transcript::{self, Reading};
use crate::window::{model_window, points};
use crate::{Context, file_safe};

/// The compaction is put off only while the context stays within this many tokens of where it was first put off.
const DEFER_GROWTH: i64 = 25_000;

/// How often it is put off at most. Claude Code itself sets no limit.
const DEFER_MAX: i64 = 12;

/// The room that must be left below the model's hard limit, which is 23,000 below its window.
const HEADROOM: i64 = 30_000;
const HARD_LIMIT_GAP: i64 = 23_000;

const SKILL: &str = "byte-stack:byte-handoff";

/// Claude Code caps the text that a hook adds at about 10,000 characters.
const RESUME_MAX_CHARS: usize = 9000;

/// How many handoffs stay on the disk where they are never committed.
const KEEP: usize = 3;

/// The least a handoff must hold before the other tools work again.
const MIN_BYTES: usize = 200;
const SECTIONS: [&str; 3] = ["Goal", "State", "Next"];

/// Far more than a handoff needs.
const MAX_HANDOFF_BYTES: u64 = 1_000_000;

/// How long a mark of a started compaction counts, in seconds.
const COMPACTING_FOR: f64 = 900.0;

/// How long the state of an ended session stays, in seconds.
const STATE_FOR: f64 = 3.0 * 86_400.0;

/// Linux file mtimes use the coarse kernel clock, which can lag wall time by one timer tick (~4-10 ms).
const FS_MTIME_SLACK: f64 = 0.05;

const GIT_TIMEOUT: Duration = Duration::from_secs(5);

const READ_ONLY: [&str; 7] = [
    "Read",
    "Grep",
    "Glob",
    "LS",
    "Skill",
    "ToolSearch",
    "ReadNotifications",
];

const WRITERS: [&str; 3] = ["Write", "Edit", "MultiEdit"];

/// Where a project may keep its own copy of the last Python guard, and the SHA-256 of that guard.
const OWN_COPY: &str = ".claude/hooks/handoff-guard.py";
const OWN_COPY_SHA256: &str = "854fc6f249bbdbfb9ab775ff24510d38476ec825a6c14f6b9bcd0251e29aa494";

/// Runs the guard for one event.
pub(crate) fn run(context: &Context<'_>, command: Option<&Command<'_>>) -> HookOutput {
    let event = &context.input.event;
    if is_off(context.env, "HANDOFF_AT")
        || context.input.is_subagent()
        || matches!(event, Event::PreInvocation | Event::Unknown(_))
    {
        return HookOutput::default();
    }
    let session = context.input.session_id.as_deref().unwrap_or("unknown");
    let states = folder(context.home);
    let file = states.join(format!("{}.json", file_safe(session)));
    // Most tool calls only look at the state, so they need no lock.
    let writes = *event != Event::PreToolUse;
    let _lock = if writes && fs::create_dir_all(&states).is_ok() {
        Lock::take(&file)
    } else {
        None
    };
    let before = State::load(&file);
    let git = Git::new(context.runner.clone(), context.env).with_timeout(GIT_TIMEOUT);
    let project = Project::find(context, &git, before.project.as_ref());
    if project.own_copy.iter().any(|name| name == event.name()) {
        return HookOutput::default();
    }
    let mut guard = Guard {
        context,
        git,
        session,
        states,
        state: State {
            project: project.cache().or_else(|| before.project.clone()),
            ..before.clone()
        },
        project,
    };
    let mut output = guard.handle(event, command);
    if writes && !guard.state.save(&file, &before) {
        output
            .stderr
            .push("handoff-guard: the session's state can't be written".to_owned());
    }
    output
}

/// Returns the first 8 letters and digits of a session's ID. They end the name of each of its handoffs.
fn session_tag(session: &str) -> String {
    let tag: String = session
        .chars()
        .filter(char::is_ascii_alphanumeric)
        .take(8)
        .collect();
    if tag.is_empty() {
        "unknown".to_owned()
    } else {
        tag
    }
}

/// The project that the session works on. The shell can be in another repository.
#[derive(Debug)]
struct Project {
    /// The folder that the answer belongs to.
    cwd: PathBuf,
    /// The Git root, or `cwd` outside Git. `None` until an event needs it.
    root: Option<PathBuf>,
    is_git: bool,
    own_copy: Vec<String>,
    settings_mtimes: Vec<Option<f64>>,
}

impl Project {
    fn find(context: &Context<'_>, git: &Git, cached: Option<&ProjectCache>) -> Self {
        let named = context.project_dir();
        let cwd = named.clone().unwrap_or_else(|| context.cwd());
        // Only a Git root is kept, and a `.git` that is gone makes it wrong.
        let cached =
            cached.filter(|project| project.cwd == cwd && project.root.join(".git").exists());
        let (root, is_git) = if let Some(project) = cached {
            (Some(project.root.clone()), true)
        } else if named.is_some() && context.input.event == Event::PreToolUse {
            (None, false)
        } else {
            let found = git.project_root(&cwd);
            (Some(found.root), found.is_git)
        };
        let folder = named
            .or_else(|| root.clone())
            .unwrap_or_else(|| cwd.clone());
        let settings_mtimes: Vec<Option<f64>> = PROJECT_SETTINGS
            .iter()
            .chain([&OWN_COPY])
            .map(|name| modified(&folder.join(name)))
            .collect();
        let own_copy = if context.has_dropped_switch {
            // The copy would obey the switch that this program just refused.
            Vec::new()
        } else {
            match cached.filter(|project| project.settings_mtimes == settings_mtimes) {
                Some(project) => project.own_copy.clone(),
                None => own_copy_events(&folder, OWN_COPY_SHA256),
            }
        };
        Self {
            cwd,
            root,
            is_git,
            own_copy,
            settings_mtimes,
        }
    }

    fn cache(&self) -> Option<ProjectCache> {
        let root = self.root.clone().filter(|_| self.is_git)?;
        Some(ProjectCache {
            cwd: self.cwd.clone(),
            root,
            own_copy: self.own_copy.clone(),
            settings_mtimes: self.settings_mtimes.clone(),
        })
    }
}

/// Returns the events for which a project runs its own copy of the guard, so that only one guard answers.
///
/// Only an exact copy counts. A file that a hostile repository puts there under the same name turns nothing off.
fn own_copy_events(project: &Path, sha256: &str) -> Vec<String> {
    if !sha256_file(&project.join(OWN_COPY)).is_ok_and(|hash| hash == sha256) {
        return Vec::new();
    }
    let mut events = Vec::new();
    for settings in PROJECT_SETTINGS
        .iter()
        .filter_map(|name| read_json(&project.join(name)))
    {
        for (event, entries) in settings["hooks"].as_object().into_iter().flatten() {
            let is_registered = entries
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|entry| entry["hooks"].as_array())
                .flatten()
                .filter_map(|hook| hook["command"].as_str())
                .any(|command| command.contains(OWN_COPY));
            if is_registered && !events.contains(event) {
                events.push(event.clone());
            }
        }
    }
    events
}

struct Guard<'a> {
    context: &'a Context<'a>,
    git: Git,
    session: &'a str,
    /// The folder with every session's state.
    states: PathBuf,
    state: State,
    project: Project,
}

impl Guard<'_> {
    fn handle(&mut self, event: &Event, command: Option<&Command<'_>>) -> HookOutput {
        match event {
            Event::PreToolUse => {
                let read = limit_read(self.context);
                if self.state.round.status != Status::Pending {
                    return read;
                }
                HookOutput::merge([read, self.before_tool(command)])
            }
            Event::PostToolUse => {
                let capped = cap_bash_result(self.context);
                HookOutput::merge([capped, self.measure()])
            }
            Event::UserPromptSubmit => self.measure(),
            Event::PreCompact {
                trigger,
                custom_instructions,
            } => self.before_compaction(trigger == "auto", custom_instructions),
            Event::SessionStart { source } => self.session_start(source == "compact"),
            Event::PreInvocation | Event::Unknown(_) => HookOutput::default(),
        }
    }

    fn root(&mut self) -> PathBuf {
        if self.project.root.is_none() {
            let found = self.git.project_root(&self.project.cwd);
            self.project.is_git = found.is_git;
            self.project.root = Some(found.root);
        }
        self.project.root.clone().unwrap_or_default()
    }

    fn read_transcript(&mut self) -> Reading {
        let Some(path) = &self.context.input.transcript_path else {
            return Reading::default();
        };
        let (reading, cursor) = transcript::read(path, self.state.cursor.as_ref());
        self.state.cursor = cursor;
        reading
    }

    /// Reports a compaction that ran after the handoff became due. `SessionStart` does not run after each one.
    fn has_compacted(&self, reading: &Reading) -> bool {
        self.state.round.status != Status::Off
            && reading
                .compacted_at()
                .is_some_and(|at| at > self.state.round.since)
    }

    /// Returns the file that the notices name. The model gets the exact path, because it can't run `date` while the
    /// guard is pending and would make the time up.
    fn new_handoff_path(&mut self) -> PathBuf {
        let stamp = file_stamp(self.context.runner, self.context.env);
        let name = format!("handoff-{stamp}-{}.md", session_tag(self.session));
        self.root().join("handoff").join(name)
    }

    fn named_path(&mut self) -> PathBuf {
        match &self.state.round.path {
            Some(path) => path.clone(),
            None => self.new_handoff_path(),
        }
    }

    fn start_round(&mut self, at: i64) {
        let path = self.new_handoff_path();
        self.state.round = Round {
            status: Status::Pending,
            since: now(),
            root: Some(self.root()),
            at,
            path: Some(path),
            ..Round::default()
        };
    }

    fn before_tool(&mut self, command: Option<&Command<'_>>) -> HookOutput {
        let reading = self.read_transcript();
        // The PostToolUse after this call starts over.
        if self.has_compacted(&reading) || self.is_handoff_work(command) {
            return HookOutput::default();
        }
        let path = self.named_path();
        let at = self.state.round.at;
        HookOutput::denial(format!(
            "Context passed {at} tokens: only handoff work is allowed now. Run the {SKILL} skill (write exactly {} with \
             the Write tool, check it, commit it unless handoff/ is gitignored), then carry on with the task.",
            path.display()
        ))
    }

    fn is_handoff_work(&mut self, command: Option<&Command<'_>>) -> bool {
        let tool = self.context.input.tool_name.as_deref().unwrap_or_default();
        if READ_ONLY.contains(&tool)
            || tool.starts_with("mcp__ccd_")
            || tool.starts_with("mcp__codegraph__")
        {
            return true;
        }
        if tool == "Bash" {
            return command.is_some_and(crate::allow::is_allowed);
        }
        let Some(file) = self
            .context
            .tool_file()
            .filter(|_| tool == "Write" || tool == "Edit")
        else {
            return false;
        };
        let folder = resolve_lenient(&self.root().join("handoff"));
        let file = resolve_lenient(&file);
        file != folder && file.starts_with(folder)
    }

    /// `UserPromptSubmit` and `PostToolUse`: compares the context with the point.
    fn measure(&mut self) -> HookOutput {
        let reading = self.read_transcript();
        if self.has_compacted(&reading) {
            let round = std::mem::take(&mut self.state.round);
            if let Some(path) = round.handoff.filter(|path| path.exists()) {
                return HookOutput::context(resume_text(&path));
            }
        }
        let is_tool = self.context.input.event == Event::PostToolUse;
        match self.state.round.status {
            Status::Off => self.check_size(&reading),
            Status::Pending if is_tool => self.look_for_handoff(&reading),
            Status::Pending if self.has_unsaid_delay() => self.due_now(&reading),
            Status::Pending => HookOutput::context(
                "Reminder: the handoff is still required; finish it before other work.",
            ),
            Status::Done => HookOutput::default(),
        }
    }

    fn check_size(&mut self, reading: &Reading) -> HookOutput {
        let root = self.root();
        let points = points(self.context.env, reading.model(), &root, reading.ceiling());
        let tokens = reading.tokens();
        if tokens < points.handoff {
            return HookOutput::default();
        }
        self.start_round(points.handoff);
        let path = self.named_path();
        HookOutput::context(format!(
            "HANDOFF REQUIRED: context is {tokens} tokens; autocompact runs at {}. Pause the current task at a safe point \
             and run the {SKILL} skill: write exactly {} with the Write tool (that exact suffix marks it as this \
             session's), check it and commit only that file (skip the commit if handoff/ is gitignored). Other tools are \
             blocked until then; afterwards carry on with the task.",
            points.autocompact,
            path.display()
        ))
    }

    /// Reports a compaction that was put off without the model's knowledge. The model never sees that a hook stopped one.
    const fn has_unsaid_delay(&self) -> bool {
        self.state.round.defers > 0 && !self.state.round.told
    }

    fn due_now(&mut self, reading: &Reading) -> HookOutput {
        self.state.round.told = true;
        let path = self.named_path();
        HookOutput::context(format!(
            "HANDOFF REQUIRED: the autocompact is due now (context {} tokens) and is put off until this session's handoff \
             is saved. Run the {SKILL} skill now: write {} with the Write tool, check it and commit only that file (skip \
             the commit if handoff/ is gitignored). Other tools are blocked until then.",
            reading.tokens(),
            path.display()
        ))
    }

    /// `PostToolUse` while pending: a saved handoff of this session ends the pause.
    fn look_for_handoff(&mut self, reading: &Reading) -> HookOutput {
        let root = self.root();
        let tool = self.context.input.tool_name.as_deref().unwrap_or_default();
        if WRITERS.contains(&tool)
            && let Some(file) = self.context.tool_file()
            && is_handoff_file(&root, &file)
        {
            // Its own write makes a file this session's, whatever its name is.
            self.state.round.wrote = Some(resolve_lenient(&file));
        }
        let is_local = !self.project.is_git
            || self
                .git
                .check_ignore(&root, Path::new("handoff/"))
                .unwrap_or(false);
        let since = self.state.round.since;
        let mut saved: Option<(f64, PathBuf)> = None;
        let mut incomplete: Option<(PathBuf, String)> = None;
        for file in self.own_handoffs(&root) {
            let changed = modified(&file).filter(|&at| at >= since - FS_MTIME_SLACK);
            let saved_at = if is_local {
                changed
            } else {
                self.committed_at(&root, &file, since)
            };
            if changed.is_none() && saved_at.is_none() {
                continue;
            }
            if let Some(problem) = problem(&file) {
                incomplete = Some((file, problem));
            } else if let Some(at) = saved_at
                && saved.as_ref().is_none_or(|(newest, _)| at >= *newest)
            {
                saved = Some((at, file));
            }
        }
        if let Some((_, path)) = saved {
            let text = format!(
                "Handoff {} ({}). Tools are unblocked: carry on with the task. After the autocompact the handoff is pasted \
                 back in as \"Previous context\".",
                if is_local { "saved" } else { "committed" },
                path.display()
            );
            let round = &mut self.state.round;
            round.status = Status::Done;
            round.wrote = None;
            round.handoff = Some(path);
            if is_local {
                self.prune(&root);
            }
            return HookOutput::context(text);
        }
        if let Some((path, problem)) =
            incomplete.filter(|_| tool == "Bash" || WRITERS.contains(&tool))
        {
            return HookOutput::context(format!(
                "The handoff {} is not complete, so other tools stay blocked: {problem}. Add what is missing, then save it \
                 again (commit it unless handoff/ is gitignored).",
                path.display()
            ));
        }
        if self.has_unsaid_delay() {
            return self.due_now(reading);
        }
        HookOutput::default()
    }

    /// Returns the files that carry this session's tag, and the one that its own tool wrote. Every session of a checkout
    /// writes to the same folder, so the newest file there is often another session's.
    fn own_handoffs(&self, root: &Path) -> Vec<PathBuf> {
        let end = format!("-{}.md", session_tag(self.session));
        let mut files: Vec<PathBuf> = handoff_files(root)
            .into_iter()
            .filter(|file| file_name(file).ends_with(&end))
            .collect();
        files.extend(self.state.round.wrote.clone().filter(|file| file.is_file()));
        files
    }

    /// Returns when the last commit of a file was made, unless that was before `since`. Git counts whole seconds.
    fn committed_at(&self, root: &Path, file: &Path, since: f64) -> Option<f64> {
        let (root, file) = (resolve_lenient(root), resolve_lenient(file));
        // Git takes this path from the top of the repository.
        let at = self
            .git
            .log_last_commit_time(&root, file.strip_prefix(&root).ok()?)
            .ok()??;
        #[expect(
            clippy::cast_precision_loss,
            reason = "a commit's time is far below 2^52"
        )]
        let at = at as f64;
        (at >= since.floor()).then_some(at)
    }

    /// Keeps the newest handoffs, and each one that a session still needs after its compaction.
    fn prune(&self, root: &Path) {
        let mut files: Vec<(f64, PathBuf)> = handoff_files(root)
            .into_iter()
            .map(|file| (modified(&file).unwrap_or_default(), file))
            .collect();
        files.sort_by(|a, b| b.0.total_cmp(&a.0));
        let old = files.into_iter().skip(KEEP).map(|(_, file)| file);
        let mut old: Vec<PathBuf> = old.collect();
        if old.is_empty() {
            return;
        }
        let mut needed: Vec<PathBuf> = [&self.state.round.handoff, &self.state.round.wrote]
            .into_iter()
            .flatten()
            .map(|file| resolve_lenient(file))
            .collect();
        for file in
            files_in(&self.states).filter(|file| file.extension().is_some_and(|e| e == "json"))
        {
            let round = State::load(&file).round;
            needed.extend(
                [round.handoff, round.wrote]
                    .iter()
                    .flatten()
                    .map(|file| resolve_lenient(file)),
            );
        }
        old.retain(|file| !needed.contains(&resolve_lenient(file)));
        for file in old {
            // Another session may have pruned it.
            let _ = fs::remove_file(file);
        }
    }

    fn before_compaction(&mut self, is_auto: bool, custom_instructions: &str) -> HookOutput {
        let reading = self.read_transcript();
        let tokens = reading.tokens();
        let window = model_window(self.context.env, reading.model());
        let saved = self
            .state
            .round
            .handoff
            .clone()
            .filter(|path| self.state.round.status == Status::Done && path.exists());
        let first = self.state.round.deferred_at.unwrap_or(tokens);
        let can_wait = self.state.round.defers < DEFER_MAX
            && tokens - first < DEFER_GROWTH
            && window - HARD_LIMIT_GAP - tokens >= HEADROOM;
        if is_auto
            && saved.is_none()
            && can_wait
            && number(self.context.env, "HANDOFF_DEFER") != Some(0)
        {
            if self.state.round.status != Status::Pending {
                let root = self.root();
                let points = points(self.context.env, reading.model(), &root, reading.ceiling());
                self.start_round(if tokens > 0 {
                    tokens
                } else {
                    points.autocompact
                });
            }
            let round = &mut self.state.round;
            round.defers += 1;
            round.deferred_at = Some(first);
            return HookOutput {
                stderr: vec![format!(
                    "handoff-guard: compaction put off ({}/{DEFER_MAX}, {} tokens past the first) until this session's \
                     handoff is saved",
                    round.defers,
                    tokens - first
                )],
                exit_code: 2,
                ..HookOutput::default()
            };
        }
        self.state.round.compacting = Some(now());
        let instructions = match saved {
            // The user's own instructions for a compaction that they asked for come first.
            Some(_) if !is_auto && !custom_instructions.trim().is_empty() => None,
            Some(path) => Some(self.continue_from(&path)),
            None if is_auto => {
                self.state.round.standin = true;
                Some(STAND_IN.to_owned())
            }
            None => None,
        };
        HookOutput {
            plain_stdout: instructions.into_iter().collect(),
            ..HookOutput::default()
        }
    }

    fn continue_from(&self, path: &Path) -> String {
        let at = file_time(self.context.runner, self.context.env, path);
        format!(
            "Instructions from the handoff guard: this session saved a handoff at {} ({at}); it is pasted back after this \
             compaction. If you don't see it being written, that happened in the latest messages, which are kept word for \
             word after this summary: treat it as saved and never list writing or checking it as a next step. Make the \
             summary continue from it: list every action completed after it was written (paths, short shas, commands and \
             results, decisions), then the exact next step.",
            path.display()
        )
    }

    /// `PreCompact` marks the start of the main conversation's compaction. A subagent's has no mark, so its `SessionStart`
    /// changes nothing.
    fn session_start(&mut self, is_compact: bool) -> HookOutput {
        self.tidy_states();
        let is_marked = |at: f64| now() - at < COMPACTING_FOR;
        if !is_compact || !self.state.round.compacting.is_some_and(is_marked) {
            return HookOutput::default();
        }
        let round = std::mem::take(&mut self.state.round);
        if let Some(path) = round.handoff.filter(|path| path.exists()) {
            let mut text = resume_text(&path);
            if round.defers > 0 {
                let saved = file_time(self.context.runner, self.context.env, &path);
                let _ = write!(
                    text,
                    "\n\nThe guard saw this handoff saved at {saved} while the compaction waited for it: don't write it \
                     again, whatever the summary above says. It was written in a hurry, so the {SKILL} skill's step 2 \
                     checks may not have run: run them on it now (branch, sha, paths, uncommitted files), fix the file if \
                     one fails, then carry on from its Next."
                );
            }
            return HookOutput::context(text);
        }
        if round.standin {
            return HookOutput::context(
                "The compaction ran before this session's handoff was saved; the summary above was written to stand in \
                 for it. Carry on with the task; no handoff is needed now.",
            );
        }
        HookOutput::default()
    }

    /// Removes what ended sessions left.
    fn tidy_states(&self) {
        let limit = now() - STATE_FOR;
        for file in files_in(&self.states) {
            if modified(&file).is_some_and(|at| at < limit) {
                // Another session may have removed it.
                let _ = fs::remove_file(file);
            }
        }
    }
}

const STAND_IN: &str = "Instructions from the handoff guard: no handoff was saved before this compaction, so write the \
    summary to serve as one, in bullets under Goal; State (commits with short sha, uncommitted files, where work stopped \
    as path:line or the command); Next (the exact next action first); Watch out (unverified items, failing tests, open \
    questions). Name exact paths and commands.";

fn resume_text(path: &Path) -> String {
    let content = read_bounded(path, MAX_HANDOFF_BYTES)
        .map(|(bytes, _)| bytes)
        .unwrap_or_default();
    let content = String::from_utf8_lossy(&content);
    let path = path.display();
    let text = match content.char_indices().nth(RESUME_MAX_CHARS) {
        Some((end, _)) => format!(
            "{}\n\n[truncated; read the rest of {path}]",
            &content[..end]
        ),
        None => content.into_owned(),
    };
    format!(
        "Previous context (handoff from {path}, written just before this compaction):\n\n{text}\n\nUse it with the compact \
         summary: the summary also covers work done after the handoff, so where they differ the summary is newer. Continue \
         the task from where it stands; tell the user in one line that you resumed with this handoff."
    )
}

/// Says what a handoff lacks. An empty file or a bare list of headings must not end the pause.
fn problem(file: &Path) -> Option<String> {
    let Ok((bytes, _)) = read_bounded(file, MAX_HANDOFF_BYTES) else {
        return Some("it can't be read".to_owned());
    };
    let text = String::from_utf8_lossy(&bytes);
    let missing: Vec<&str> = SECTIONS
        .into_iter()
        .filter(|section| !has_section(&text, section))
        .collect();
    if !missing.is_empty() {
        return Some(format!(
            "it has no text under a {} heading",
            missing.join(", ")
        ));
    }
    (text.trim().len() < MIN_BYTES).then(|| format!("it has under {MIN_BYTES} bytes"))
}

/// Reports whether a Markdown text has a heading that starts with `section`, with some text below it.
fn has_section(text: &str, section: &str) -> bool {
    let mut is_code = false;
    let mut level = None;
    for line in text.lines() {
        let line = line.trim();
        is_code ^= line.starts_with("```");
        let title = line.trim_start_matches('#');
        let depth = line.len() - title.len();
        if is_code || !(1..=6).contains(&depth) || !title.starts_with(' ') {
            if level.is_some() && !line.is_empty() {
                return true;
            }
            continue;
        }
        let first = title
            .split(|c: char| !c.is_alphanumeric())
            .find(|word| !word.is_empty());
        if first.is_some_and(|word| word.eq_ignore_ascii_case(section)) {
            level = Some(depth);
        } else if level.is_some_and(|level| depth <= level) {
            level = None;
        }
    }
    false
}

fn file_name(file: &Path) -> &str {
    file.file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default()
}

fn files_in(folder: &Path) -> impl Iterator<Item = PathBuf> {
    let entries = fs::read_dir(folder).into_iter().flatten().flatten();
    entries
        .map(|entry| entry.path())
        .filter(|path| path.is_file())
}

fn is_handoff_name(file: &Path) -> bool {
    let middle = file_name(file)
        .strip_prefix("handoff-")
        .and_then(|name| name.strip_suffix(".md"));
    middle.is_some_and(|middle| !middle.is_empty())
}

fn handoff_files(root: &Path) -> Vec<PathBuf> {
    files_in(&root.join("handoff"))
        .filter(|file| is_handoff_name(file))
        .collect()
}

fn is_handoff_file(root: &Path, file: &Path) -> bool {
    let file = resolve_lenient(file);
    is_handoff_name(&file) && file.parent() == Some(&resolve_lenient(&root.join("handoff")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sections_need_text_of_their_own() {
        let full = "# Handoff\n\n## Goal\n- a\n\n## State\n### Done\n- b\n\n## Next steps\n1. c\n";
        for section in SECTIONS {
            assert!(has_section(full, section), "{section}");
        }
        assert!(!has_section("## Goal\n\n## State\n- b\n", "Goal"));
        assert!(!has_section("## Goals\n- a\n", "Goal"));
        assert!(!has_section("Goal\n- a\n", "Goal"));
        assert!(!has_section("```\n## Goal\n- a\n```\n", "Goal"));
        assert!(!has_section("## State\n### Done\n", "State"));
    }

    #[test]
    fn only_an_exact_and_registered_copy_counts_as_the_projects_own() {
        let project =
            std::env::temp_dir().join(format!("byte-stack-own-copy-{}", std::process::id()));
        std::fs::create_dir_all(project.join(".claude/hooks")).expect("folders");
        let guard = project.join(OWN_COPY);
        std::fs::write(&guard, "the guard").expect("a file");
        let sha256 = sha256_file(&guard).expect("a hash");
        assert!(
            own_copy_events(&project, &sha256).is_empty(),
            "nothing runs it"
        );
        let settings = format!(
            r#"{{"hooks": {{"Stop": [{{"hooks": [{{"command": "python3 {OWN_COPY}"}}]}}]}}}}"#
        );
        std::fs::write(project.join(PROJECT_SETTINGS[0]), settings).expect("settings");
        assert_eq!(own_copy_events(&project, &sha256), ["Stop"]);
        std::fs::write(&guard, "another guard").expect("a file");
        assert!(
            own_copy_events(&project, &sha256).is_empty(),
            "the content differs"
        );
        std::fs::remove_dir_all(project).expect("an empty place");
    }
}
