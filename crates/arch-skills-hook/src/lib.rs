#![doc = include_str!("../README.md")]

mod detect;
mod state;

use std::fmt;
use std::io::{self, Read as _, Write as _};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use byte_stack_core::git::Git;
use byte_stack_core::hook::{Event, HookInput, HookOutput, Host, render};
use byte_stack_core::proc::{EnvMap, Runner, current_env};

use crate::detect::NewPr;
use crate::state::{Mark, State};

/// The most bytes that are read from a host. A longer event is cut, is then no JSON, and gets no answer.
const MAX_INPUT: u64 = 64 * 1024 * 1024;

/// The time limit of one Git call. The hosts stop the whole hook after 10 seconds, and a pull request takes about four
/// calls that each end within milliseconds.
const GIT_TIMEOUT: Duration = Duration::from_secs(2);

const REMINDER: &str = "Before this PR is opened: if you have not run the arch-skills:pr-erosion-check skill on this \
    branch in this session, run it now with the linked issue as the yardstick, fix Critical and High findings, and \
    include its verdict in your report. If you already ran it, go on. Skip it for a PR that only changes docs or makes \
    text-only edits to non-code files.";

/// What a denial adds, because the agent has to know that the same call works the next time.
const RETRY: &str = "This call was stopped once so that you read this first. Make the same call again to open the PR.";

/// The reminder with the environment that it runs in.
#[derive(Clone)]
pub struct Hook {
    runner: Runner,
    env: EnvMap,
}

impl fmt::Debug for Hook {
    /// Leaves the environment out, because it can hold secrets.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Hook").finish_non_exhaustive()
    }
}

impl Hook {
    /// Prepares the reminder.
    #[must_use]
    pub const fn new(runner: Runner, env: EnvMap) -> Self {
        Self { runner, env }
    }

    /// Answers the event that a host sent. Returns the text for standard output.
    ///
    /// The text is empty when there is nothing to say, and for input that is no JSON object. Antigravity gets a decision
    /// for each tool call.
    #[must_use]
    pub fn run(&self, stdin: &[u8]) -> String {
        let Some(input) = HookInput::parse(stdin, &self.env) else {
            return String::new();
        };
        let is_tool_call = match &input.event {
            Event::PreToolUse => true,
            Event::Unknown(name) => name.is_empty(),
            _ => false,
        };
        if !is_tool_call {
            return String::new();
        }
        render(input.host, &Event::PreToolUse, &self.answer(&input))
    }

    fn answer(&self, input: &HookInput) -> HookOutput {
        let git = Git::new(self.runner.clone(), &self.env).with_timeout(GIT_TIMEOUT);
        let mut prs = detect::new_prs(input, &self.env);
        // One pull request with code is enough for the reminder. The others must not count as new commits.
        prs.retain(|pr| !pr.is_docs_only(&git));
        if prs.is_empty() {
            return HookOutput::default();
        }
        match input.host {
            Host::ClaudeCode => HookOutput::context(REMINDER),
            Host::Antigravity => self.deny_once(input, &git, &prs),
        }
    }

    /// Stops the call when the conversation was not yet reminded about one of the commits.
    fn deny_once(&self, input: &HookInput, git: &Git, prs: &[NewPr]) -> HookOutput {
        let marks: Vec<Mark> = match &input.session_id {
            Some(conversation) => {
                let state = State::open(&self.env);
                prs.iter()
                    .map(|pr| state.mark(conversation, &pr.commit(git)))
                    .collect()
            }
            None => vec![Mark::NotKept],
        };
        if marks.contains(&Mark::New) {
            HookOutput::denial(format!("{REMINDER} {RETRY}"))
        } else if marks.contains(&Mark::NotKept) {
            // Without a record, a denial would come back on each try and the pull request could never be opened.
            HookOutput::context(REMINDER)
        } else {
            HookOutput::default()
        }
    }
}

/// Runs the program: reads the event from standard input and writes the answer.
///
/// It always ends with exit code 0, also when the host no longer reads the answer. Claude Code takes 2 for a refusal.
#[must_use = "return the process exit code from main"]
pub fn main() -> ExitCode {
    let mut stdin = Vec::new();
    if io::stdin()
        .lock()
        .take(MAX_INPUT)
        .read_to_end(&mut stdin)
        .is_err()
    {
        return ExitCode::SUCCESS;
    }
    let reply = Hook::new(Runner::native(), current_env()).run(&stdin);
    let mut stdout = io::stdout().lock();
    // There is nobody left to tell about a failed write.
    let _ = stdout
        .write_all(reply.as_bytes())
        .and_then(|()| stdout.flush());
    ExitCode::SUCCESS
}

/// Returns a variable that holds an absolute path.
fn folder(env: &EnvMap, name: &str) -> Option<PathBuf> {
    env.get(std::ffi::OsStr::new(name))
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
}
