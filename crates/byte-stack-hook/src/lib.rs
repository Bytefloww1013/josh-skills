#![doc = include_str!("../README.md")]

mod allow;
mod claims;
mod clock;
mod command;
mod drift;
mod handoff;
mod output;
mod settings;
mod state;
mod transcript;
mod window;

use std::ffi::OsStr;
use std::io::{self, Read as _};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::{env, fmt};

use byte_stack_core::git::Git;
use byte_stack_core::hook::{HookInput, HookOutput, render};
use byte_stack_core::proc::{EnvMap, Runner, current_env, finish};
use byte_stack_core::shell::ShellContext;

use crate::command::Command;

/// The most bytes that a host may send. A larger event is an error, and the hook then does nothing.
const MAX_INPUT: u64 = 256 * 1024 * 1024;

/// What the program prints for one event, and its exit code.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Reply {
    /// The text for standard output, in the host's form.
    pub stdout: String,
    /// The text for standard error.
    pub stderr: String,
    /// The exit code. Claude Code reads 2 as "stop".
    pub code: i32,
}

/// The guards with the environment that they run in.
#[derive(Clone)]
pub struct Hook {
    runner: Runner,
    env: EnvMap,
    exe: Option<PathBuf>,
}

impl fmt::Debug for Hook {
    /// Leaves the environment out, because it can hold secrets.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Hook").finish_non_exhaustive()
    }
}

impl Hook {
    /// Prepares the guards. They start no process of their own until [`with_exe`](Self::with_exe) names the program.
    #[must_use]
    pub const fn new(runner: Runner, env: EnvMap) -> Self {
        Self {
            runner,
            env,
            exe: None,
        }
    }

    /// Names the program that a guard starts for work that takes longer than an event may.
    #[must_use]
    pub fn with_exe(mut self, exe: impl Into<PathBuf>) -> Self {
        self.exe = Some(exe.into());
        self
    }

    /// Asks a marketplace for the newest version of a plugin, and keeps the answer for a later event.
    pub fn refresh(&self, marketplace: &str, plugin: &str) {
        drift::refresh(&self.runner, &self.env, marketplace, plugin);
    }

    /// Runs every guard for the event that a host sent, and puts their answers together.
    ///
    /// Input that is empty, no JSON or no object gives an empty reply with exit code 0. A fault in the host must not stop
    /// the user's work.
    #[must_use]
    pub fn run(&self, stdin: &[u8]) -> Reply {
        let Some(input) = HookInput::parse(stdin, &self.env) else {
            return Reply::default();
        };
        let Some(home) = settings::home(&self.env) else {
            return Reply::default();
        };
        let mut env = self.env.clone();
        let dropped = settings::drop_project_switches(&mut env, |env| {
            named_project(env).or_else(|| {
                let cwd = input.cwd.clone()?;
                Some(Git::new(self.runner.clone(), env).project_root(&cwd).root)
            })
        });
        let context = Context {
            input: &input,
            env: &env,
            runner: &self.runner,
            home: &home,
            exe: self.exe.as_deref(),
            has_dropped_switch: !dropped.is_empty(),
        };
        let output = context.run_guards();
        let mut stderr = output.stderr.join("\n");
        if !stderr.is_empty() {
            stderr.push('\n');
        }
        Reply {
            stdout: render(input.host, &input.event, &output),
            stderr,
            code: output.exit_code,
        }
    }
}

/// One event, and what a guard may use to answer it.
struct Context<'a> {
    input: &'a HookInput,
    /// The environment, without the switches that the project may not set.
    env: &'a EnvMap,
    runner: &'a Runner,
    home: &'a Path,
    exe: Option<&'a Path>,
    /// Whether the project's settings tried to turn a guard off.
    has_dropped_switch: bool,
}

impl Context<'_> {
    fn run_guards(&self) -> HookOutput {
        let command = self.input.tool_command().map(|text| {
            let context = ShellContext {
                cwd: self.input.tool_cwd(),
                home: Some(self.home.to_path_buf()),
            };
            Command::new(text, context)
        });
        let mut output = HookOutput::merge([
            handoff::run(self, command.as_ref()),
            drift::run(self, command.as_ref()),
        ]);
        // The checks of a post can take minutes, so none runs for a command that is refused anyway.
        if output.deny.is_empty() {
            output = HookOutput::merge([output, claims::run(self, command.as_ref())]);
        }
        output
    }

    /// Returns the project that the host names. The shell can have moved to another folder.
    fn project_dir(&self) -> Option<PathBuf> {
        named_project(self.env)
    }

    /// Returns the session's folder.
    fn cwd(&self) -> PathBuf {
        let cwd = self.input.cwd.clone();
        cwd.or_else(|| env::current_dir().ok())
            .unwrap_or_else(|| PathBuf::from("/"))
    }

    /// Returns the file that the tool reads or writes, from the root.
    fn tool_file(&self) -> Option<PathBuf> {
        let file = self.input.tool_file_path()?;
        Some(match file.strip_prefix("~") {
            Ok(rest) => self.home.join(rest),
            Err(_) => self.cwd().join(file),
        })
    }
}

/// Returns an ID or a name as a file's name.
fn file_safe(name: &str) -> String {
    let safe = |c: char| {
        if c.is_ascii_alphanumeric() || "-_.".contains(c) {
            c
        } else {
            '_'
        }
    };
    name.chars().map(safe).collect()
}

fn named_project(env: &EnvMap) -> Option<PathBuf> {
    env.get(OsStr::new("CLAUDE_PROJECT_DIR"))
        .filter(|folder| !folder.is_empty())
        .map(PathBuf::from)
}

/// Runs the program: reads the event from standard input and writes the answer.
///
/// Every fault of the program itself ends with exit code 0 and no answer, so that the host goes on.
#[must_use = "return the process exit code from main"]
pub fn main() -> ExitCode {
    let mut hook = Hook::new(Runner::native(), current_env());
    let args: Vec<String> = env::args().skip(1).collect();
    if let [flag, marketplace, plugin] = &*args
        && flag == drift::REFRESH
    {
        hook.refresh(marketplace, plugin);
        return ExitCode::SUCCESS;
    }
    if let Ok(exe) = env::current_exe() {
        hook = hook.with_exe(exe);
    }
    let mut stdin = Vec::new();
    let read = io::stdin()
        .lock()
        .take(MAX_INPUT + 1)
        .read_to_end(&mut stdin);
    let is_whole =
        read.is_ok_and(|bytes| u64::try_from(bytes).is_ok_and(|bytes| bytes <= MAX_INPUT));
    let reply = if is_whole {
        hook.run(&stdin)
    } else {
        Reply::default()
    };
    let mut stderr = io::stderr().lock();
    let _ = io::Write::write_all(&mut stderr, reply.stderr.as_bytes());
    let code = finish(
        &mut io::stdout().lock(),
        &mut stderr,
        reply.stdout.as_bytes(),
        reply.code,
    );
    ExitCode::from(u8::try_from(code).unwrap_or(0))
}
