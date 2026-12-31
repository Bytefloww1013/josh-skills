//! Bounded subprocesses: no shell, a time limit, and a kill of the whole process group when the limit passes.

use std::backtrace::Backtrace;
use std::collections::BTreeMap;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::io::{self, BufRead as _, BufReader, Read, Write as _};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStringExt as _;
use std::os::unix::fs::PermissionsExt as _;
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt as _, ExitStatusExt as _};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::thread;
use std::time::{Duration, Instant};

use crate::safety::FixedError;

/// The environment of a process.
pub type EnvMap = BTreeMap<OsString, OsString>;

/// The only folders that a claims check may run a program from.
pub const SAFE_PATH: &str = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin";

/// The most bytes that one output stream may hold. A larger output is an error, so a runaway tool can't fill memory.
pub const MAX_OUTPUT: usize = 64 * 1024 * 1024;

/// The longest time limit that an environment variable can set, one day.
const MAX_LIMIT_SECONDS: f64 = 86_400.0;

/// Returns this process's environment.
#[must_use]
pub fn current_env() -> EnvMap {
    std::env::vars_os().collect()
}

/// Reads a number of seconds from an environment variable. Anything but a number above 0 and up to one day gives `default`.
#[must_use]
pub fn time_limit(env: &EnvMap, variable: &str, default: Duration) -> Duration {
    env.get(OsStr::new(variable))
        .and_then(|raw| raw.to_str()?.trim().parse::<f64>().ok())
        .filter(|&seconds| seconds > 0.0 && seconds <= MAX_LIMIT_SECONDS)
        .map_or(default, Duration::from_secs_f64)
}

/// Finds an executable regular file by name in a `PATH` value. Only absolute folders count, so the current folder never does.
#[must_use]
pub fn find_program(name: &str, path: &OsStr) -> Option<PathBuf> {
    if name.is_empty() || name.contains('/') {
        return None;
    }
    std::env::split_paths(path)
        .filter(|folder| folder.is_absolute())
        .map(|folder| folder.join(name))
        .find(|file| is_executable(file))
}

/// Reports a regular file, or a symlink to one, that has an executable bit.
#[must_use]
pub fn is_executable(path: &Path) -> bool {
    path.metadata()
        .is_ok_and(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
}

/// Where a program's name is looked up.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Lookup {
    /// The absolute folders on the call's own `PATH`.
    #[default]
    Path,
    /// [`SAFE_PATH`] only.
    Safe,
}

/// One program call.
#[derive(Clone, Debug)]
pub struct Call {
    program: String,
    args: Vec<OsString>,
    lookup: Lookup,
    cwd: Option<PathBuf>,
    env: EnvMap,
    stdin: Option<Vec<u8>>,
    timeout: Duration,
}

impl Call {
    /// Prepares a call with an environment and a time limit. The input is empty.
    pub fn new(
        program: impl Into<String>,
        args: impl IntoIterator<Item = impl Into<OsString>>,
        env: EnvMap,
        timeout: Duration,
    ) -> Self {
        Self {
            program: program.into(),
            args: args.into_iter().map(Into::into).collect(),
            lookup: Lookup::Path,
            cwd: None,
            env,
            stdin: None,
            timeout,
        }
    }

    /// Looks the program up in [`SAFE_PATH`] only.
    #[must_use]
    pub const fn safe_lookup(mut self) -> Self {
        self.lookup = Lookup::Safe;
        self
    }

    /// Sets the folder that the program starts in.
    #[must_use]
    pub fn cwd(mut self, cwd: impl Into<PathBuf>) -> Self {
        self.cwd = Some(cwd.into());
        self
    }

    /// Sets the bytes of the program's input.
    #[must_use]
    pub fn stdin(mut self, bytes: impl Into<Vec<u8>>) -> Self {
        self.stdin = Some(bytes.into());
        self
    }

    /// Returns the program's name.
    #[must_use]
    pub fn program(&self) -> &str {
        &self.program
    }

    /// Returns the arguments after the program's name.
    #[must_use]
    pub fn args(&self) -> &[OsString] {
        &self.args
    }

    /// Returns the environment of the call.
    #[must_use]
    pub const fn env(&self) -> &EnvMap {
        &self.env
    }

    /// Returns the time limit.
    #[must_use]
    pub const fn timeout(&self) -> Duration {
        self.timeout
    }

    fn command(&self) -> Result<Command, ProcError> {
        let mut command = Command::new(self.find()?);
        self.set_up(command.args(&self.args));
        Ok(command)
    }

    /// Returns the path of the program.
    fn find(&self) -> Result<PathBuf, ProcError> {
        let empty = OsString::new();
        let path = match self.lookup {
            Lookup::Path => self.env.get(OsStr::new("PATH")).unwrap_or(&empty),
            Lookup::Safe => OsStr::new(SAFE_PATH),
        };
        let direct = Path::new(&self.program);
        let program = if direct.is_absolute() && self.lookup == Lookup::Path {
            is_executable(direct).then(|| direct.to_path_buf())
        } else {
            find_program(&self.program, path)
        };
        program.ok_or_else(|| ProcError::new(Kind::Missing))
    }

    /// Gives a command the environment and the folder of this call, and a process group of its own.
    fn set_up(&self, command: &mut Command) {
        command.env_clear().envs(&self.env).process_group(0);
        if let Some(cwd) = &self.cwd {
            command.current_dir(cwd);
        }
    }
}

/// What a finished program returned.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Output {
    /// The exit code, or minus the signal number when a signal ended the program.
    pub code: i32,
    /// The bytes on standard output.
    pub stdout: Vec<u8>,
    /// The bytes on standard error. They can hold a path or a secret, so never print them as they are.
    pub stderr: Vec<u8>,
}

impl Output {
    /// Reports exit code 0.
    #[must_use]
    pub const fn success(&self) -> bool {
        self.code == 0
    }

    /// Returns standard output as text, with a replacement character for each invalid byte.
    #[must_use]
    pub fn stdout_text(&self) -> String {
        String::from_utf8_lossy(&self.stdout).into_owned()
    }

    /// Returns standard error as text, with a replacement character for each invalid byte.
    #[must_use]
    pub fn stderr_text(&self) -> String {
        String::from_utf8_lossy(&self.stderr).into_owned()
    }
}

/// A program that did not run to its end.
#[derive(Debug)]
pub struct ProcError {
    kind: Kind,
    backtrace: Backtrace,
}

#[derive(Debug)]
enum Kind {
    Missing,
    TimedOut,
    TooLarge,
    Io(io::Error),
}

impl ProcError {
    fn new(kind: Kind) -> Self {
        Self {
            kind,
            backtrace: Backtrace::capture(),
        }
    }

    /// Reports a program that is not in the folders that were searched.
    #[must_use]
    pub const fn is_missing(&self) -> bool {
        matches!(self.kind, Kind::Missing)
    }

    /// Reports a program that was killed because its time was up.
    #[must_use]
    pub const fn is_timeout(&self) -> bool {
        matches!(self.kind, Kind::TimedOut)
    }

    /// Returns where the error was made, when `RUST_BACKTRACE` asks for it.
    pub const fn backtrace(&self) -> &Backtrace {
        &self.backtrace
    }

    /// Returns the error as fixed text.
    #[must_use]
    pub const fn fixed(&self) -> FixedError {
        FixedError::new(match self.kind {
            Kind::Missing => "the program is not installed or not on PATH",
            Kind::TimedOut => "the program did not finish in time",
            Kind::TooLarge => "the program printed too much",
            Kind::Io(_) => "the program did not start",
        })
    }
}

impl fmt::Display for ProcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.fixed().fmt(f)
    }
}

impl std::error::Error for ProcError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match &self.kind {
            Kind::Io(error) => Some(error),
            Kind::Missing | Kind::TimedOut | Kind::TooLarge => None,
        }
    }
}

/// Runs programs.
#[derive(Clone, Debug, Default)]
pub struct Runner {
    #[cfg(feature = "test-util")]
    mock: Option<RunnerMock>,
}

impl Runner {
    /// Runs real programs.
    #[must_use]
    pub fn native() -> Self {
        Self::default()
    }

    /// Answers every call from a queue, and never starts a program.
    #[cfg(feature = "test-util")]
    #[must_use]
    pub fn new_mocked() -> (Self, RunnerMock) {
        let mock = RunnerMock::default();
        let runner = Self {
            mock: Some(mock.clone()),
        };
        (runner, mock)
    }

    /// Runs a program to its end and collects its output.
    ///
    /// When the time is up, the program and everything it started in its process group are killed. That also ends
    /// a call whose program is done but left a child that holds the output open.
    ///
    /// # Errors
    ///
    /// Returns a [`ProcError`] when the program is missing, does not start, takes too long or prints too much.
    pub fn run(&self, call: &Call) -> Result<Output, ProcError> {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &self.mock {
            return mock.answer(call);
        }
        let mut command = call.command()?;
        command.stdin(if call.stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        });
        run_to_end(&mut command, call)
    }

    /// Runs a program as [`Self::run`] does, in a process group of its own that also ends when the guard does.
    ///
    /// The program gets no input: a [`Call::stdin`] has no effect. What it leaves in its group when it is done ends with
    /// the guard.
    ///
    /// # Errors
    ///
    /// Returns a [`ProcError`] in the same cases as [`Self::run`].
    pub fn run_guarded(&self, call: &Call, guard: &Guard) -> Result<Output, ProcError> {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &self.mock {
            return mock.answer(call);
        }
        let mut command = guard.shell_for(&call.find()?)?;
        call.set_up(command.args(&call.args));
        let output = run_to_end(&mut command, call)?;
        // Only the shell starts its first line of errors with this name, and only when it can't start the program.
        if !output.success() && output.stderr.starts_with(MEMBER_NAME.as_bytes()) {
            return Err(io_error(io::Error::other("the shell can't start it")));
        }
        Ok(output)
    }

    /// Starts a program and returns at once. Its input and output are empty, and it outlives this process.
    ///
    /// # Errors
    ///
    /// Returns a [`ProcError`] when the program is missing or does not start.
    pub fn spawn_detached(&self, call: &Call) -> Result<(), ProcError> {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &self.mock {
            return mock.answer(call).map(drop);
        }
        call.command()?
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map(drop)
            .map_err(|error| ProcError::new(Kind::Io(error)))
    }
}

/// Starts a program of a [`Guard`], after a reader in the same process group that kills the group when the guard ends.
///
/// The input is the guard's socket. The reader waits for a line or the end of it, and gets one of them when the process
/// that has the guard drops it or is gone, whatever the reason was. A `0` always means the group of the caller, so the
/// `kill` can't reach another program, even when the number of a group that ended has a new owner. `exec` keeps the
/// process, so the program leads the group, and its exit code or signal arrives as it is.
///
/// The reader holds none of the program's output, and the program doesn't get the socket. A background job reads
/// `/dev/null` unless its input is named, so the socket moves to 3 first.
const MEMBER: &str = r#"
exec 3<&0 </dev/null
( trap '' HUP INT QUIT TERM; { read -r line <&3; kill -s KILL 0; } >/dev/null 2>&1 & )
exec 3<&-
exec "$@"
"#;

/// The name that the shell of [`MEMBER`] gives itself in its own errors.
const MEMBER_NAME: &str = "byte-stack guard: ";

/// Makes the folder of a [`Guard`], prints its absolute path, and removes it when all groups are gone.
///
/// `PIPE` is ignored for the case that nobody reads the path any more.
///
/// The standard error is the other end of the socket that the readers of [`MEMBER`] have. When the input ends, `yes`
/// writes a line for each reader. It stops when nobody has that end any more, so when each reader is dead. The `KILL`
/// that ended a reader went to its whole group at once. A process that was just killed can still finish a write, so the
/// folder may need a second try. A test can leave a folder that it made read-only.
const CLEANER: &str = r#"
exec 3>&2 2>/dev/null
trap '' HUP INT PIPE QUIT TERM
folder=$(mktemp -d) && folder=$(CDPATH='' cd -- "$folder" && pwd -P) || exit 1
printf '%s\n' "$folder"
exec >&-
read -r line
yes '' >&3
exec 3>&-
for try in 1 2 3 4 5 6 7 8 9 10; do
	rm -rf -- "$folder" && exit
	chmod -R u+rwX -- "$folder"
	sleep 0.1
done
exit 1
"#;

/// Ends programs that must not outlive this process, and has a temporary folder for them.
///
/// [`Runner::run_guarded`] gives each program a process group of its own. When the guard is dropped, or this process is
/// killed, each group kills itself, and then the folder is removed. A program that moves to another group or session is
/// not covered.
#[derive(Debug)]
pub struct Guard {
    /// The end of the socket that each program's reader gets a copy of.
    members: Option<UnixStream>,
    /// The input of the cleaner. Its end is the sign to clean up.
    pipe: Option<ChildStdin>,
    cleaner: Child,
    folder: PathBuf,
}

impl Guard {
    /// Starts the guard and waits for its folder.
    ///
    /// # Errors
    ///
    /// Returns a [`ProcError`] when the shell does not start or can't make the folder.
    pub fn start(env: &EnvMap) -> Result<Self, ProcError> {
        let (members, held) = UnixStream::pair().map_err(io_error)?;
        let mut cleaner = Command::new("/bin/sh")
            .args(["-c", CLEANER])
            .env_clear()
            .envs(env)
            .env("PATH", SAFE_PATH)
            .process_group(0)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(OwnedFd::from(held))
            .spawn()
            .map_err(io_error)?;
        let mut line = Vec::new();
        if let Some(out) = cleaner.stdout.take() {
            BufReader::new(out)
                .read_until(b'\n', &mut line)
                .map_err(io_error)?;
        }
        if line.pop() != Some(b'\n') {
            // The shell has ended, and this frees its number.
            let _ = cleaner.wait();
            return Err(io_error(io::Error::other("no temporary folder")));
        }
        Ok(Self {
            members: Some(members),
            pipe: cleaner.stdin.take(),
            cleaner,
            folder: OsString::from_vec(line).into(),
        })
    }

    /// Returns the absolute path of the temporary folder. Only this user can read it.
    #[must_use]
    pub fn folder(&self) -> &Path {
        &self.folder
    }

    /// Returns the shell that starts a program of this guard. The program's arguments can follow.
    fn shell_for(&self, program: &Path) -> Result<Command, ProcError> {
        let socket = self.members.as_ref().map(UnixStream::try_clone);
        let socket = socket.transpose().map_err(io_error)?;
        let mut command = Command::new("/bin/sh");
        command
            .args(["-c", MEMBER, MEMBER_NAME.trim_end_matches(": ")])
            .arg(program)
            .stdin(socket.map_or_else(Stdio::null, |end| OwnedFd::from(end).into()));
        Ok(command)
    }
}

impl Drop for Guard {
    /// Waits until the groups are dead and the folder is gone.
    fn drop(&mut self) {
        self.members = None;
        self.pipe = None;
        // Nothing is left to do for a process that is gone already.
        let _ = self.cleaner.wait();
    }
}

fn io_error(error: io::Error) -> ProcError {
    ProcError::new(Kind::Io(error))
}

/// Starts a program, and waits for its end. On an error its whole group is killed.
fn run_to_end(command: &mut Command, call: &Call) -> Result<Output, ProcError> {
    let mut child = command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(io_error)?;
    let result = collect(&mut child, call);
    if result.is_err() {
        kill_group(&child);
        // The kill can only fail for a process that is gone, and then this returns at once.
        let _ = child.kill();
        let _ = child.wait();
    }
    result
}

fn collect(child: &mut Child, call: &Call) -> Result<Output, ProcError> {
    // A limit too large for the clock is no limit that this process can reach.
    let deadline = Instant::now().checked_add(call.timeout);
    if let (Some(mut pipe), Some(bytes)) = (child.stdin.take(), call.stdin.clone()) {
        // A program may exit without reading its input, so a closed pipe is fine.
        thread::spawn(move || {
            let _ = pipe.write_all(&bytes);
        });
    }
    let stdout = child.stdout.take().map(drain);
    let stderr = child.stderr.take().map(drain);
    let stdout = read_until(stdout, deadline)?;
    let stderr = read_until(stderr, deadline)?;
    let mut pause = Duration::from_micros(100);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let code = status
                    .code()
                    .or_else(|| status.signal().map(|signal| -signal))
                    .unwrap_or(-1);
                return Ok(Output {
                    code,
                    stdout,
                    stderr,
                });
            }
            Ok(None) if left(deadline).is_zero() => return Err(ProcError::new(Kind::TimedOut)),
            Ok(None) => {
                thread::sleep(pause.min(left(deadline)));
                pause = (pause * 2).min(Duration::from_millis(10));
            }
            Err(error) => return Err(ProcError::new(Kind::Io(error))),
        }
    }
}

fn left(deadline: Option<Instant>) -> Duration {
    deadline.map_or(Duration::MAX, |at| {
        at.saturating_duration_since(Instant::now())
    })
}

/// Reads a pipe to its end in a thread, up to one byte over the limit.
fn drain(pipe: impl Read + Send + 'static) -> Receiver<io::Result<Vec<u8>>> {
    let (send, receive) = channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        let read = pipe.take(MAX_OUTPUT as u64 + 1).read_to_end(&mut bytes);
        // After a timeout nobody waits for the answer.
        let _ = send.send(read.map(|_| bytes));
    });
    receive
}

fn read_until(
    pipe: Option<Receiver<io::Result<Vec<u8>>>>,
    deadline: Option<Instant>,
) -> Result<Vec<u8>, ProcError> {
    let Some(pipe) = pipe else {
        return Ok(Vec::new());
    };
    match pipe.recv_timeout(left(deadline)) {
        Ok(Ok(bytes)) if bytes.len() > MAX_OUTPUT => Err(ProcError::new(Kind::TooLarge)),
        Ok(Ok(bytes)) => Ok(bytes),
        Ok(Err(error)) => Err(ProcError::new(Kind::Io(error))),
        Err(_) => Err(ProcError::new(Kind::TimedOut)),
    }
}

fn kill_group(child: &Child) {
    if let Ok(id) = i32::try_from(child.id())
        && let Some(group) = rustix::process::Pid::from_raw(id)
    {
        // The group is gone when every process in it has ended.
        let _ = rustix::process::kill_process_group(group, rustix::process::Signal::KILL);
    }
}

const NOT_SIGNED_IN: FixedError = FixedError::new("gh is not signed in: run `gh auth login`");

/// The exit code that `gh` uses when no account is signed in.
const GH_NO_AUTH: i32 = 4;

crate::rx::rx! { RATE_LIMIT = r"(?i)rate limit|HTTP 429" }
crate::rx::rx! { SIGNED_OUT = r"(?i)gh auth login|HTTP 401|bad credentials" }
crate::rx::rx! {
    NO_ACCESS = r"(?i)could not resolve to a|HTTP 40[34]|not accessible|SAML|required scopes"
}
crate::rx::rx! {
    NO_NETWORK = concat!(
        r"(?i)error connecting to|dial tcp|no such host|connection re(?:fused|set)",
        r"|network is unreachable|(?:i/o|handshake) timeout",
    )
}

/// Says what a failed `gh` call means, from its exit code and what it printed.
///
/// `gh` can print a path or a name, so its own text never becomes a part of the answer.
#[must_use]
pub fn gh_failure(code: i32, stderr: &str) -> FixedError {
    if code == GH_NO_AUTH {
        return NOT_SIGNED_IN;
    }
    if RATE_LIMIT.is_match(stderr, false) {
        FixedError::new("GitHub's rate limit is reached: wait until it resets, then try again")
    } else if SIGNED_OUT.is_match(stderr, false) {
        NOT_SIGNED_IN
    } else if NO_ACCESS.is_match(stderr, false) {
        FixedError::new(
            "GitHub did not find the pull request or the repository, or your account has no access: check the URL \
             and `gh auth status`",
        )
    } else if NO_NETWORK.is_match(stderr, false) {
        FixedError::new("gh could not reach GitHub: check the network, then try again")
    } else {
        FixedError::counted(
            "gh failed with exit code ",
            i64::from(code),
            ": run `gh auth status` to look for the cause, then try again",
        )
    }
}

/// Runs `gh` and returns what it printed.
///
/// # Errors
///
/// Returns fixed text that says what went wrong and what to do.
pub fn gh(
    runner: &Runner,
    args: &[&str],
    env: &EnvMap,
    timeout: Duration,
) -> Result<String, FixedError> {
    let call = Call::new("gh", args, crate::git::clean_git_env(env), timeout);
    match runner.run(&call) {
        Ok(output) if output.success() => Ok(output.stdout_text()),
        Ok(output) => Err(gh_failure(output.code, &output.stderr_text())),
        Err(error) if error.is_timeout() => Err(FixedError::new(
            "gh did not answer in time: check the network, then try again",
        )),
        Err(_) => Err(FixedError::new(
            "gh did not start: install it, or put it on PATH",
        )),
    }
}

/// Writes a program's output, and returns the exit code that the program should end with.
///
/// A closed pipe or a full disk gives one fixed line on `err` and the code 2, so that a caller never takes a cut
/// output for a whole one.
///
/// # Examples
///
/// ```
/// use byte_stack_core::proc::finish;
///
/// let (mut out, mut err) = (Vec::new(), Vec::new());
/// assert_eq!(finish(&mut out, &mut err, b"PASS\n", 0), 0);
/// assert_eq!(out, b"PASS\n");
/// ```
pub fn finish(out: &mut impl io::Write, err: &mut impl io::Write, bytes: &[u8], code: i32) -> i32 {
    if out.write_all(bytes).and_then(|()| out.flush()).is_ok() {
        return code;
    }
    // Nothing is left to try when this write fails too, and the code still tells.
    drop(err.write_all(b"can't write the output\n"));
    2
}

/// The messages of a tool that reads one pull request with `gh pr view`.
pub mod gh_pr_view {
    use crate::safety::FixedError;

    /// `gh` did not start.
    pub const MISSING: FixedError = FixedError::new("gh CLI is not installed or not on PATH");
    /// `gh` took too long.
    pub const TIMED_OUT: FixedError = FixedError::new("gh pr view timed out");
    /// `gh` returned an error.
    pub const FAILED: FixedError =
        FixedError::new("gh pr view failed. Check the PR number, repository, and authentication.");
    /// `gh` printed something else than the fields that were asked for.
    pub const BAD_JSON: FixedError = FixedError::new("gh pr view returned unexpected JSON");
}

#[cfg(feature = "test-util")]
mod mock {
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex, PoisonError};

    use super::{Call, Kind, Output, ProcError};

    /// Scripts the answers of a mocked [`Runner`](super::Runner) and records its calls.
    #[derive(Clone, Debug, Default)]
    pub struct RunnerMock(Arc<Mutex<State>>);

    #[derive(Debug, Default)]
    struct State {
        answers: VecDeque<Result<Output, Kind>>,
        calls: Vec<Call>,
    }

    impl RunnerMock {
        fn add(&self, answer: Result<Output, Kind>) {
            self.0
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .answers
                .push_back(answer);
        }

        /// Queues a finished program.
        pub fn output(&self, code: i32, stdout: &str, stderr: &str) {
            self.add(Ok(Output {
                code,
                stdout: stdout.into(),
                stderr: stderr.into(),
            }));
        }

        /// Queues a program that takes too long.
        pub fn timeout(&self) {
            self.add(Err(Kind::TimedOut));
        }

        /// Queues a program that is not installed.
        pub fn missing(&self) {
            self.add(Err(Kind::Missing));
        }

        /// Returns every call so far.
        #[must_use]
        pub fn calls(&self) -> Vec<Call> {
            self.0
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .calls
                .clone()
        }

        /// Takes the next answer. A call that the test did not script finds no program.
        pub(super) fn answer(&self, call: &Call) -> Result<Output, ProcError> {
            let mut state = self.0.lock().unwrap_or_else(PoisonError::into_inner);
            state.calls.push(call.clone());
            let answer = state.answers.pop_front().unwrap_or(Err(Kind::Missing));
            answer.map_err(ProcError::new)
        }
    }
}
#[cfg(feature = "test-util")]
pub use mock::RunnerMock;
