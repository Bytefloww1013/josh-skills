//! Bounded Git calls that no inherited variable can point at another repository.

use std::backtrace::Backtrace;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::os::unix::ffi::OsStrExt as _;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use sha1::{Digest as _, Sha1};

use crate::fs_safe::hex;
use crate::proc::{Call, EnvMap, Output, ProcError, Runner};
use crate::safety::FixedError;

/// The variables that redirect Git's repository lookup. Git sets some of them for its own hooks.
pub const GIT_ENV_DROP: [&str; 5] = [
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
];

/// The files and folders in a Git directory that show an unfinished merge, rebase, cherry-pick, revert or bisect.
const OPERATION_MARKERS: [&str; 6] = [
    "rebase-merge",
    "rebase-apply",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
];

/// The extensions of files that hold only documentation.
const DOC_EXTENSIONS: [&str; 6] = ["md", "mdx", "markdown", "txt", "rst", "adoc"];

/// The time limit of a call that has none of its own.
const DEFAULT_TIMEOUT: Duration = Duration::from_secs(30);

/// Returns an environment without [`GIT_ENV_DROP`], and with English messages that this module can read.
#[must_use]
pub fn clean_git_env(env: &EnvMap) -> EnvMap {
    let mut clean: EnvMap = env
        .iter()
        .filter(|(name, _)| !GIT_ENV_DROP.iter().any(|drop| name.as_os_str() == *drop))
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    clean.insert("LC_ALL".into(), "C".into());
    clean
}

/// Returns the object ID that Git gives a file with these bytes in a SHA-1 repository.
#[must_use]
pub fn git_blob_sha1(content: &[u8]) -> String {
    let mut hasher = Sha1::new();
    hasher.update(format!("blob {}\0", content.len()));
    hasher.update(content);
    hex(&hasher.finalize())
}

/// A Git call that gave no usable answer.
#[derive(Debug)]
pub struct GitError {
    kind: Kind,
    backtrace: Backtrace,
}

#[derive(Debug)]
enum Kind {
    NotARepo,
    Failed(i32),
    BadOutput,
    BadArgument,
    Proc(ProcError),
}

impl GitError {
    fn new(kind: Kind) -> Self {
        Self {
            kind,
            backtrace: Backtrace::capture(),
        }
    }

    /// Reports a folder that is in no Git worktree.
    #[must_use]
    pub const fn is_not_a_repo(&self) -> bool {
        matches!(self.kind, Kind::NotARepo)
    }

    /// Reports a call that was stopped because its time was up.
    #[must_use]
    pub const fn is_timeout(&self) -> bool {
        matches!(&self.kind, Kind::Proc(error) if error.is_timeout())
    }

    /// Returns the exit code of a Git call that ran and failed.
    #[must_use]
    pub const fn exit_code(&self) -> Option<i32> {
        match self.kind {
            Kind::Failed(code) => Some(code),
            Kind::NotARepo | Kind::BadOutput | Kind::BadArgument | Kind::Proc(_) => None,
        }
    }

    /// Returns where the error was made, when `RUST_BACKTRACE` asks for it.
    pub const fn backtrace(&self) -> &Backtrace {
        &self.backtrace
    }

    /// Returns the error as fixed text.
    #[must_use]
    pub fn fixed(&self) -> FixedError {
        match &self.kind {
            Kind::NotARepo => FixedError::new("not a Git worktree"),
            Kind::Failed(code) => {
                FixedError::counted("git failed with exit code ", i64::from(*code), "")
            }
            Kind::BadOutput => FixedError::new("git printed an answer that is not readable"),
            Kind::BadArgument => FixedError::new("refused an unsafe argument for git"),
            Kind::Proc(error) if error.is_timeout() => {
                FixedError::new("git did not finish in time")
            }
            Kind::Proc(error) if error.is_missing() => {
                FixedError::new("git is not installed or not on PATH")
            }
            Kind::Proc(_) => FixedError::new("git did not run"),
        }
    }
}

impl fmt::Display for GitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.fixed().fmt(f)
    }
}

impl std::error::Error for GitError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match &self.kind {
            Kind::Proc(error) => Some(error),
            Kind::NotARepo | Kind::Failed(_) | Kind::BadOutput | Kind::BadArgument => None,
        }
    }
}

/// The folder that a hook works in.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ProjectRoot {
    /// The top of the worktree, or the folder that was asked about when it is in none.
    pub root: PathBuf,
    /// Whether `root` came from Git.
    pub is_git: bool,
}

/// One line of `git status --porcelain`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StatusEntry {
    /// The two status letters, such as ` M` or `??`.
    pub code: [u8; 2],
    /// The path in the worktree, relative to its top.
    pub path: PathBuf,
    /// Where a renamed or copied file came from.
    pub source: Option<PathBuf>,
}

impl StatusEntry {
    /// Returns every path of the entry that lies below `scope`, relative to `scope`.
    #[must_use]
    pub fn paths_below(&self, scope: &Path) -> Vec<&Path> {
        std::iter::once(&self.path)
            .chain(&self.source)
            .filter_map(|path| path.strip_prefix(scope).ok())
            .collect()
    }
}

/// Runs Git with a cleaned environment and a time limit.
#[derive(Clone, Debug)]
pub struct Git {
    runner: Runner,
    env: EnvMap,
    timeout: Duration,
}

impl Git {
    /// Prepares Git calls. The environment is cleaned with [`clean_git_env`] first.
    #[must_use]
    pub fn new(runner: Runner, env: &EnvMap) -> Self {
        Self {
            runner,
            env: clean_git_env(env),
            timeout: DEFAULT_TIMEOUT,
        }
    }

    /// Returns the same Git with another time limit for each call.
    #[must_use]
    pub fn with_timeout(&self, timeout: Duration) -> Self {
        Self {
            timeout,
            ..self.clone()
        }
    }

    fn run<A: AsRef<OsStr>>(&self, repo: &Path, args: &[A]) -> Result<Output, GitError> {
        let lead = [OsStr::new("-C"), repo.as_os_str()];
        let all = lead.into_iter().chain(args.iter().map(AsRef::as_ref));
        let call = Call::new("git", all, self.env.clone(), self.timeout);
        self.runner
            .run(&call)
            .map_err(|error| GitError::new(Kind::Proc(error)))
    }

    fn ok<A: AsRef<OsStr>>(&self, repo: &Path, args: &[A]) -> Result<Vec<u8>, GitError> {
        let output = self.run(repo, args)?;
        if output.success() {
            return Ok(output.stdout);
        }
        let stderr = output.stderr_text();
        let outside = ["not a git repository", "must be run in a work tree"];
        Err(GitError::new(
            if outside.iter().any(|text| stderr.contains(text)) {
                Kind::NotARepo
            } else {
                Kind::Failed(output.code)
            },
        ))
    }

    /// Returns the top of the worktree that holds `cwd`, or `None` outside one.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] for any other failure, such as a repository of another owner.
    pub fn checkout(&self, cwd: &Path) -> Result<Option<PathBuf>, GitError> {
        match self.worktree_root(cwd) {
            Ok(root) => Ok(Some(root)),
            Err(error) if error.is_not_a_repo() => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Returns the top of the worktree that holds `cwd`.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when `cwd` is in no worktree or Git fails.
    pub fn worktree_root(&self, cwd: &Path) -> Result<PathBuf, GitError> {
        let out = self.ok(cwd, &["rev-parse", "--show-toplevel"])?;
        Ok(path_of(out.strip_suffix(b"\n").unwrap_or(&out)))
    }

    /// Returns the top of the worktree for a hook, which has to go on when Git fails: then it is `cwd` itself.
    #[must_use]
    pub fn project_root(&self, cwd: &Path) -> ProjectRoot {
        match self.worktree_root(cwd) {
            Ok(root) if root.to_str().is_some_and(|text| !text.is_empty()) => {
                ProjectRoot { root, is_git: true }
            }
            Ok(_) | Err(_) => ProjectRoot {
                root: cwd.to_path_buf(),
                is_git: false,
            },
        }
    }

    /// Runs `git rev-parse` with fixed arguments and returns its answer without the last newline.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails or its answer is not UTF-8.
    pub fn rev_parse(&self, repo: &Path, args: &[&str]) -> Result<String, GitError> {
        let mut all = vec!["rev-parse"];
        all.extend(args);
        self.text(repo, &all)
    }

    /// Returns the full ID of the commit at `HEAD`.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when there is no commit yet or Git fails.
    pub fn head_sha(&self, repo: &Path) -> Result<String, GitError> {
        self.rev_parse(repo, &["--verify", "--quiet", "HEAD"])
    }

    /// Returns the default branch of `origin`, as the last clone or `git remote set-head` saw it.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when the repository does not know it or Git fails.
    pub fn default_branch(&self, repo: &Path) -> Result<String, GitError> {
        let name = self.text(
            repo,
            &["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        )?;
        name.strip_prefix("origin/")
            .filter(|branch| !branch.is_empty())
            .map(str::to_owned)
            .ok_or_else(|| GitError::new(Kind::BadOutput))
    }

    /// Lists the files that the commits of `HEAD` change since they left `base`. A renamed file is there twice.
    ///
    /// `base` is a branch name. The branch of `origin` comes before a local one.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when `base` is no branch name, when there is no such branch or when Git fails.
    pub fn changed_files(&self, repo: &Path, base: &str) -> Result<Vec<PathBuf>, GitError> {
        if base.is_empty() || base.starts_with('-') || base.contains('\0') {
            return Err(GitError::new(Kind::BadArgument));
        }
        let commit = |name: &str| {
            let name = format!("{name}^{{commit}}");
            self.rev_parse(repo, &["--verify", "--quiet", &name])
        };
        let base = commit(&format!("refs/remotes/origin/{base}")).or_else(|_| commit(base))?;
        let range = format!("{base}...HEAD");
        let out = self.ok(
            repo,
            &["diff", "--no-renames", "--name-only", "-z", &range, "--"],
        )?;
        Ok(split_z(&out))
    }

    /// Reports whether the commits of `HEAD` change files, and only documentation. Without a `base`, it takes the
    /// default branch of `origin`.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when the base is not known or Git fails.
    pub fn is_docs_only(&self, repo: &Path, base: Option<&str>) -> Result<bool, GitError> {
        let files = match base {
            Some(base) => self.changed_files(repo, base),
            None => self.changed_files(repo, &self.default_branch(repo)?),
        }?;
        Ok(!files.is_empty() && files.iter().all(|file| is_doc(file)))
    }

    /// Returns where Git keeps one of its own files, which differs in a linked worktree.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn rev_parse_git_path(&self, repo: &Path, name: &str) -> Result<PathBuf, GitError> {
        let out = self.ok(repo, &["rev-parse", "--git-path", name])?;
        Ok(repo.join(path_of(out.strip_suffix(b"\n").unwrap_or(&out))))
    }

    /// Reports an unfinished merge, rebase, cherry-pick, revert or bisect. It makes one Git call.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn operation_in_progress(&self, repo: &Path) -> Result<bool, GitError> {
        let mut args = vec!["rev-parse"];
        for marker in OPERATION_MARKERS {
            args.extend(["--git-path", marker]);
        }
        let out = self.ok(repo, &args)?;
        // A folder name can hold a newline. Then the lines are no paths, and no answer can be trusted.
        let paths: Vec<&[u8]> = out.trim_ascii_end().split(|&byte| byte == b'\n').collect();
        if paths.len() != OPERATION_MARKERS.len() {
            return Err(GitError::new(Kind::BadOutput));
        }
        Ok(paths
            .into_iter()
            .any(|path| repo.join(path_of(path)).symlink_metadata().is_ok()))
    }

    /// Lists changed files, below `scope` when one is given. `untracked_all` names each file in an untracked folder.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails or its answer has another form.
    pub fn status_porcelain_z(
        &self,
        repo: &Path,
        scope: Option<&Path>,
        untracked_all: bool,
    ) -> Result<Vec<StatusEntry>, GitError> {
        let mut args: Vec<OsString> = vec!["status".into(), "--porcelain".into(), "-z".into()];
        if untracked_all {
            args.push("--untracked-files=all".into());
        }
        if let Some(scope) = scope {
            args.extend(["--".into(), literal(scope)]);
        }
        parse_status(&self.ok(repo, &args)?).ok_or_else(|| GitError::new(Kind::BadOutput))
    }

    /// Lists the tracked files as (mode, path), in path order. A file with a merge conflict is there once.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn ls_files_s_z(&self, repo: &Path) -> Result<Vec<(String, PathBuf)>, GitError> {
        let out = self.ok(repo, &["ls-files", "-s", "-z"])?;
        let mut files: Vec<(String, PathBuf)> = Vec::new();
        for entry in out.split(|&byte| byte == 0) {
            let Some(tab) = entry.iter().position(|&byte| byte == b'\t') else {
                continue;
            };
            let mode = entry[..tab].split(|&byte| byte == b' ').next();
            let mode = String::from_utf8_lossy(mode.unwrap_or_default()).into_owned();
            files.push((mode, path_of(&entry[tab + 1..])));
        }
        files.sort_by(|(_, a), (_, b)| a.as_os_str().cmp(b.as_os_str()));
        files.dedup_by(|(_, later), (_, first)| later == first);
        Ok(files)
    }

    /// Lists the tracked files in Git's order.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn ls_files_z(&self, repo: &Path) -> Result<Vec<PathBuf>, GitError> {
        let out = self.ok(repo, &["ls-files", "-z"])?;
        Ok(split_z(&out))
    }

    /// Reports whether Git ignores a path.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn check_ignore(&self, repo: &Path, path: &Path) -> Result<bool, GitError> {
        let args = [
            OsStr::new("check-ignore"),
            OsStr::new("-q"),
            OsStr::new("--"),
            path.as_os_str(),
        ];
        let output = self.run(repo, &args)?;
        match output.code {
            0 => Ok(true),
            1 => Ok(false),
            code => Err(GitError::new(Kind::Failed(code))),
        }
    }

    /// Returns when the last commit that changed a path was made, in seconds since 1970, or `None` without one.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when Git fails.
    pub fn log_last_commit_time(&self, repo: &Path, path: &Path) -> Result<Option<i64>, GitError> {
        let args = [
            "log".into(),
            "-1".into(),
            "--format=%ct".into(),
            "--".into(),
            literal(path),
        ];
        let out = self.ok(repo, &args)?;
        let text = String::from_utf8_lossy(&out);
        match text.trim() {
            "" => Ok(None),
            time => match time.parse() {
                Ok(seconds) => Ok(Some(seconds)),
                Err(_) => Err(GitError::new(Kind::BadOutput)),
            },
        }
    }

    /// Fetches one ref. Git never asks for a password.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when the remote or the ref starts with `-`, or when Git fails.
    pub fn fetch(&self, clone: &Path, remote: &str, spec: &str) -> Result<(), GitError> {
        let mut quiet = self.clone();
        quiet.env.insert("GIT_TERMINAL_PROMPT".into(), "0".into());
        let args = ["fetch", "--quiet", plain(remote)?, plain(spec)?];
        quiet.ok(clone, &args).map(drop)
    }

    /// Returns the text of an object, such as `FETCH_HEAD:path/file`.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] when the name starts with `-`, when Git fails, or when the object is not UTF-8.
    pub fn show(&self, clone: &Path, spec: &str) -> Result<String, GitError> {
        let out = self.ok(clone, &["show", plain(spec)?])?;
        String::from_utf8(out)
            .ok()
            .ok_or_else(|| GitError::new(Kind::BadOutput))
    }

    /// Puts one folder back to the state of `HEAD`, and deletes its untracked files.
    ///
    /// This loses uncommitted work below `scope`. It refuses a scope that is absolute, empty or leaves the repository.
    ///
    /// # Errors
    ///
    /// Returns a [`GitError`] for such a scope or when Git fails.
    pub fn restore_paths(&self, repo: &Path, scope: &Path) -> Result<(), GitError> {
        let mut names = scope.components().peekable();
        if names.peek().is_none() || !names.all(|name| matches!(name, Component::Normal(_))) {
            return Err(GitError::new(Kind::BadArgument));
        }
        for command in [
            &["reset", "--quiet", "HEAD", "--"][..],
            &["checkout", "--quiet", "HEAD", "--"],
            &["clean", "-fdq", "--"],
        ] {
            let mut args: Vec<OsString> = command.iter().map(Into::into).collect();
            args.push(literal(scope));
            self.ok(repo, &args)?;
        }
        Ok(())
    }

    fn text(&self, repo: &Path, args: &[&str]) -> Result<String, GitError> {
        let out = self.ok(repo, args)?;
        let mut text = String::from_utf8(out)
            .ok()
            .ok_or_else(|| GitError::new(Kind::BadOutput))?;
        text.truncate(text.trim_end_matches('\n').len());
        Ok(text)
    }
}

/// Refuses a value that Git would read as an option.
fn plain(value: &str) -> Result<&str, GitError> {
    if value.is_empty() || value.starts_with('-') {
        Err(GitError::new(Kind::BadArgument))
    } else {
        Ok(value)
    }
}

/// Makes a pathspec that matches one path from the top of the repo, with no wildcard.
fn literal(path: &Path) -> OsString {
    let mut spec = OsString::from(":(top,literal)");
    spec.push(path);
    spec
}

fn is_doc(file: &Path) -> bool {
    file.extension().is_some_and(|extension| {
        DOC_EXTENSIONS
            .iter()
            .any(|doc| extension.eq_ignore_ascii_case(doc))
    })
}

fn path_of(bytes: &[u8]) -> PathBuf {
    PathBuf::from(OsStr::from_bytes(bytes))
}

fn split_z(bytes: &[u8]) -> Vec<PathBuf> {
    bytes
        .split(|&byte| byte == 0)
        .filter(|entry| !entry.is_empty())
        .map(path_of)
        .collect()
}

fn parse_status(bytes: &[u8]) -> Option<Vec<StatusEntry>> {
    let mut entries = Vec::new();
    let mut fields = bytes.split(|&byte| byte == 0).filter(|f| !f.is_empty());
    while let Some(field) = fields.next() {
        let (&[index, tree, b' '], path) = field.split_first_chunk()? else {
            return None;
        };
        let mut source = None;
        if [index, tree].iter().any(|code| b"RC".contains(code)) {
            source = Some(path_of(fields.next()?));
        }
        entries.push(StatusEntry {
            code: [index, tree],
            path: path_of(path),
            source,
        });
    }
    Some(entries)
}
