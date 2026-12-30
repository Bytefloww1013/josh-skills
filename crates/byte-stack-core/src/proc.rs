//! Bounded subprocesses: no shell, a time limit, and a kill of the whole process group when the limit passes.

use std::backtrace::Backtrace;
use std::collections::BTreeMap;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::io::{self, BufRead as _, BufReader, Read, Write as _};
use std::os::unix::ffi::OsStringExt as _;
use std::os::unix::fs::PermissionsExt as _;
use std::os::unix::process::{CommandExt as _, ExitStatusExt as _};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{Receiver, channel};
use std::sync::{Mutex, PoisonError};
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
        let mut command = Command::new(program.ok_or_else(|| ProcError::new(Kind::Missing))?);
        command
            .args(&self.args)
            .env_clear()
            .envs(&self.env)
            .process_group(0);
        if let Some(cwd) = &self.cwd {
            command.current_dir(cwd);
        }
        Ok(command)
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
        let mut child = start(&mut command)?;
        let result = collect(&mut child, call);
        if result.is_err() {
            kill_group(&child);
            stop(&mut child);
        }
        result
    }

    /// Runs a program as [`Self::run`] does, but in the process group of the guard, which kills it at the latest when
    /// this process ends.
    ///
    /// The program gets no input: a [`Call::stdin`] has no effect. When the time is up, only the program itself is
    /// killed. What it started ends with the guard.
    ///
    /// # Errors
    ///
    /// Returns a [`ProcError`] in the same cases as [`Self::run`], and when the guard is gone.
    pub fn run_guarded(&self, call: &Call, guard: &Guard) -> Result<Output, ProcError> {
        #[cfg(feature = "test-util")]
        if let Some(mock) = &self.mock {
            return mock.answer(call);
        }
        let mut command = call.command()?;
        command.stdin(Stdio::null());
        let mut child = guard.start_member(command)?;
        let result = collect(&mut child, call);
        if result.is_err() {
            stop(&mut child);
        }
        result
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

/// The leader of the process group of a [`Guard`]. It waits for the end of its input, which nobody writes to.
///
/// That end comes when the process that started it closes the pipe or is gone, whatever the reason was. The leader then
/// kills its own group and so itself. A `0` always means the group of the caller, so this can't reach another program.
const LEADER: &str = r"
trap '' HUP INT QUIT TERM
read -r line
kill -s KILL 0
";

/// Makes the folder of a [`Guard`], prints its absolute path, and removes it when the group is gone.
///
/// Only the leader holds the other end of its input, so the input ends when the leader is dead. The `KILL` that ended
/// the leader went to the whole group at once. A process that was just killed can still finish a write, so the folder may
/// need a second try. A test can leave a folder that it made read-only.
const CLEANER: &str = r#"
trap '' HUP INT QUIT TERM
folder=$(mktemp -d) && folder=$(CDPATH='' cd -- "$folder" && pwd -P) || exit 1
printf '%s\n' "$folder"
exec >&-
read -r line
for try in 1 2 3 4 5 6 7 8 9 10; do
	rm -rf -- "$folder" && exit
	chmod -R u+rwX -- "$folder"
	sleep 0.1
done
exit 1
"#;

/// One process group for programs that must not outlive this process, and a temporary folder for them.
///
/// [`Runner::run_guarded`] starts its programs in the group. When the guard is dropped, or this process is killed, the
/// leader of the group kills all of it, and then the folder is removed. A program that moves to another group or session
/// is not covered.
#[derive(Debug)]
pub struct Guard {
    /// The lock keeps a start in the group apart from the check that the leader still runs.
    leader: Mutex<Child>,
    /// The input of the leader. Its end is the sign to clean up.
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
        let shell = |script, stdout: Stdio| {
            Command::new("/bin/sh")
                .args(["-c", script])
                .env_clear()
                .envs(env)
                .env("PATH", SAFE_PATH)
                .process_group(0)
                .stdin(Stdio::piped())
                .stdout(stdout)
                .stderr(Stdio::null())
                .spawn()
                .map_err(io_error)
        };
        let mut cleaner = shell(CLEANER, Stdio::piped())?;
        let mut line = Vec::new();
        if let Some(out) = cleaner.stdout.take() {
            BufReader::new(out)
                .read_until(b'\n', &mut line)
                .map_err(io_error)?;
        }
        if line.pop() != Some(b'\n') {
            return Err(io_error(io::Error::other("no temporary folder")));
        }
        // The leader gets the only copy of this end. Without a leader it closes here, and the cleaner ends.
        let held = cleaner.stdin.take().map_or_else(Stdio::null, Stdio::from);
        let mut leader = shell(LEADER, held)?;
        Ok(Self {
            pipe: leader.stdin.take(),
            leader: Mutex::new(leader),
            cleaner,
            folder: OsString::from_vec(line).into(),
        })
    }

    /// Returns the absolute path of the temporary folder. Only this user can read it.
    #[must_use]
    pub fn folder(&self) -> &Path {
        &self.folder
    }

    /// Starts a program in the group. A dead leader protects nothing, and its number can go to another program, so then
    /// this fails.
    fn start_member(&self, mut command: Command) -> Result<Child, ProcError> {
        let mut leader = self.leader.lock().unwrap_or_else(PoisonError::into_inner);
        if leader.try_wait().map_err(io_error)?.is_some() {
            return Err(io_error(io::Error::other("the guard is gone")));
        }
        // The leader has not been waited for, so the system can't have given its number away.
        let group =
            i32::try_from(leader.id()).map_err(|error| io_error(io::Error::other(error)))?;
        start(command.process_group(group))
    }
}

impl Drop for Guard {
    /// Waits until the group is dead and the folder is gone.
    fn drop(&mut self) {
        self.pipe = None;
        // Nothing is left to do for a process that is gone already.
        let leader = self
            .leader
            .get_mut()
            .unwrap_or_else(PoisonError::into_inner);
        let _ = leader.wait();
        let _ = self.cleaner.wait();
    }
}

fn io_error(error: io::Error) -> ProcError {
    ProcError::new(Kind::Io(error))
}

fn start(command: &mut Command) -> Result<Child, ProcError> {
    command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(io_error)
}

/// Kills a program, and waits for it.
fn stop(child: &mut Child) {
    // The kill can only fail for a process that is gone, and then this returns at once.
    let _ = child.kill();
    let _ = child.wait();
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
