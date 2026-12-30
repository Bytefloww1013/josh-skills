#![doc = include_str!("../README.md")]

mod changelog;

use std::ffi::{OsStr, OsString};
use std::io::{self, Read as _};
use std::os::unix::ffi::OsStrExt as _;
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use byte_stack_core::fs_safe::{AssetWrite, Fs, read_bounded, write_asset};
use byte_stack_core::git::{Git, clean_git_env};
use byte_stack_core::json::{Style, dumps};
use byte_stack_core::proc::{Call, MAX_OUTPUT, Runner, current_env, finish, gh_failure};
use byte_stack_core::rx::unix_line_ends;
use byte_stack_core::safety::FixedError;
use serde_json::Value;

use crate::changelog::{Added, Changelog, MAX_BULLETS, Version, sentence};

const USAGE: &str = include_str!("usage.txt");

/// The folder whose changes the changelog lists.
const PLUGIN: &str = "plugins/byte-stack/";

/// One small `gh` request takes about a second. More than this means that the network or the sign-in hangs.
const GH_TIMEOUT: Duration = Duration::from_secs(30);

const BAD_ARGUMENTS: FixedError =
    FixedError::new("invalid or missing arguments. Run with --help for usage.");
const UNREADABLE: FixedError = FixedError::new("could not read --changelog");

/// Why the program stopped.
enum Stop {
    /// The version has no room for one more bullet.
    Full {
        pr: String,
        version: Version,
    },
    Failed(FixedError),
}

impl From<FixedError> for Stop {
    fn from(error: FixedError) -> Self {
        Self::Failed(error)
    }
}

fn main() -> ExitCode {
    let args: Vec<OsString> = std::env::args_os().skip(1).collect();
    let (code, out, err) = match run(args) {
        Ok(out) => (0, out, String::new()),
        Err(Stop::Full { pr, version }) => (
            1,
            String::new(),
            format!(
                "version {version} already has {MAX_BULLETS} bullets. Combine related bullets and keep every PR \
                 number in the trailing comment (for example, <!-- #1 #2 -->) before adding PR #{pr}."
            ),
        ),
        Err(Stop::Failed(error)) => (2, String::new(), error.to_string()),
    };
    if !err.is_empty() {
        eprintln!("update_changelog: {err}");
    }
    let code = finish(&mut io::stdout(), &mut io::stderr(), out.as_bytes(), code);
    ExitCode::from(u8::try_from(code).unwrap_or(2))
}

fn run(args: Vec<OsString>) -> Result<String, Stop> {
    if args.iter().any(|arg| arg == "-h" || arg == "--help") {
        return Ok(USAGE.to_owned());
    }
    if args.len() == 1 && args[0] == "parse" {
        return parse_input();
    }
    add(Options::parse(args)?)
}

/// Checks the changelog on standard input, and prints what is in it.
fn parse_input() -> Result<String, Stop> {
    let mut bytes = Vec::new();
    io::stdin()
        .lock()
        .take(MAX_OUTPUT as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| FixedError::from_io(&error))?;
    if bytes.len() > MAX_OUTPUT {
        return Err(UNREADABLE.into());
    }
    let changelog = Changelog::parse(&text(bytes)?)?;
    Ok(dumps(&changelog.json(), Style::SORTED) + "\n")
}

fn text(bytes: Vec<u8>) -> Result<String, FixedError> {
    String::from_utf8(bytes)
        .map(unix_line_ends)
        .map_err(|_error| UNREADABLE)
}

/// The arguments of a run that adds a pull request.
#[derive(Default)]
struct Options {
    words: Vec<OsString>,
    changelog: Option<OsString>,
    repo: Option<OsString>,
    title: Option<OsString>,
    files: Option<Vec<OsString>>,
}

impl Options {
    fn parse(args: Vec<OsString>) -> Result<Self, FixedError> {
        let mut options = Self::default();
        let mut args = args.into_iter().peekable();
        let is_option = |arg: &OsString| arg.as_bytes().starts_with(b"-") && arg.len() > 1;
        while let Some(arg) = args.next() {
            if !is_option(&arg) {
                options.words.push(arg);
                continue;
            }
            // A joined value can start with a dash or hold anything else, as the title of a pull request can.
            // It need not be UTF-8, as a file name can be any bytes.
            let bytes = arg.as_bytes();
            let (name, value) = match bytes.iter().position(|byte| *byte == b'=') {
                Some(at) => (
                    &bytes[..at],
                    Some(OsStr::from_bytes(&bytes[at + 1..]).into()),
                ),
                None => (bytes, None),
            };
            if name == b"--files" {
                let files = options.files.get_or_insert_default();
                files.extend(value);
                while let Some(file) = args.next_if(|next| !is_option(next)) {
                    files.push(file);
                }
                continue;
            }
            let slot = match name {
                b"--changelog" => &mut options.changelog,
                b"--repo" => &mut options.repo,
                b"--title" => &mut options.title,
                _ => return Err(BAD_ARGUMENTS),
            };
            let value = value.or_else(|| args.next_if(|next| !is_option(next)));
            *slot = Some(value.ok_or(BAD_ARGUMENTS)?);
        }
        Ok(options)
    }
}

/// What the program needs to know about a pull request.
struct PullRequest {
    title: String,
    is_merged: bool,
    touches_plugin: bool,
}

fn add(options: Options) -> Result<String, Stop> {
    let [pr, version] = <[OsString; 2]>::try_from(options.words).map_err(|_words| BAD_ARGUMENTS)?;
    let pr = pr
        .into_string()
        .ok()
        .filter(|pr| {
            pr.len() <= 10 && !pr.starts_with('0') && pr.bytes().all(|b| b.is_ascii_digit())
        })
        .filter(|pr| !pr.is_empty())
        .ok_or(FixedError::new("pr must be a positive integer"))?;
    let version = version.to_str().and_then(Version::parse);
    let version = version.ok_or(FixedError::new("version must use MAJOR.MINOR.PATCH format"))?;
    let found = match (options.title, options.files) {
        (None, None) => fetch(&pr, options.repo)?,
        (None, Some(_)) => return Err(FixedError::new("--files requires --title").into()),
        (Some(_), None) => return Err(FixedError::new("--title requires --files").into()),
        (Some(title), Some(files)) => PullRequest {
            title: title.into_string().map_err(|_title| {
                FixedError::new("PR title must be a single line of plain text")
            })?,
            is_merged: true,
            touches_plugin: files.iter().any(|file| is_in_plugin(file.as_bytes())),
        },
    };
    if !found.is_merged {
        return Ok(format!("Skipped PR #{pr}: PR is not merged.\n"));
    }
    if !found.touches_plugin {
        return Ok(format!(
            "Skipped PR #{pr}: no files changed under {PLUGIN}.\n"
        ));
    }
    let sentence = sentence(&found.title)?;
    let path = match options.changelog {
        Some(path) => std::env::current_dir()
            .map_err(|error| FixedError::from_io(&error))?
            .join(path),
        None => default_changelog()?,
    };
    let old = match read_bounded(&path, MAX_OUTPUT as u64) {
        Ok((bytes, false)) => Some(bytes),
        Err(error) if error.is_not_found() => None,
        Ok((_, true)) | Err(_) => return Err(UNREADABLE.into()),
    };
    let mut changelog = match &old {
        Some(bytes) => Changelog::parse(&text(bytes.clone())?)?,
        None => Changelog::new(),
    };
    match changelog.add(&pr, version, &sentence)? {
        Added::Recorded => return Ok(format!("Unchanged: PR #{pr} is already recorded.\n")),
        Added::Full => return Err(Stop::Full { pr, version }),
        Added::Yes => {}
    }
    let rendered = changelog.render();
    let write = AssetWrite {
        content: rendered.as_bytes(),
        expected: old.as_deref(),
        executable: false,
    };
    let (Some(folder), Some(name)) = (path.parent(), path.file_name()) else {
        return Err(UNREADABLE.into());
    };
    // `write_asset` makes a missing folder, but here one means a wrong path.
    let is_written = folder.is_dir()
        && write_asset(&Fs::native(), folder, &[name], write, |_staged| Ok(())).is_ok();
    if !is_written {
        return Err(FixedError::new("could not write --changelog").into());
    }
    Ok(format!("Added PR #{pr} to version {version}.\n"))
}

fn is_in_plugin(path: &[u8]) -> bool {
    path.starts_with(PLUGIN.as_bytes()) && path.len() > PLUGIN.len()
}

fn default_changelog() -> Result<PathBuf, FixedError> {
    let cwd = std::env::current_dir().map_err(|error| FixedError::from_io(&error))?;
    let root = Git::new(Runner::native(), &current_env()).worktree_root(&cwd);
    Ok(root
        .map_err(|error| error.fixed())?
        .join(PLUGIN)
        .join("CHANGELOG.md"))
}

/// Reads a pull request with `gh`. The answer of `gh` never becomes a part of an error.
fn fetch(pr: &str, repo: Option<OsString>) -> Result<PullRequest, FixedError> {
    let args = ["pr", "view", pr, "--json", "title,files,state"].map(OsString::from);
    let repo = repo.into_iter().flat_map(|repo| ["--repo".into(), repo]);
    let env = clean_git_env(&current_env());
    let call = Call::new("gh", args.into_iter().chain(repo), env, GH_TIMEOUT);
    let output = match Runner::native().run(&call) {
        Ok(output) if output.success() => output.stdout,
        Ok(output) => {
            let reason = gh_failure(output.code, &output.stderr_text());
            return Err(FixedError::new("gh pr view failed. ").joined(&reason));
        }
        Err(error) if error.is_missing() => {
            return Err(FixedError::new("gh CLI is not installed or not on PATH"));
        }
        Err(error) if error.is_timeout() => return Err(FixedError::new("gh pr view timed out")),
        Err(_) => return Err(FixedError::new("gh pr view failed. gh did not start.")),
    };
    let answer: Value = serde_json::from_slice(&output)
        .map_err(|_error| FixedError::new("gh pr view failed. Its answer is not valid JSON."))?;
    let read = || {
        let files = answer.get("files")?.as_array()?;
        let paths: Option<Vec<&str>> = files
            .iter()
            .map(|file| file.get("path")?.as_str())
            .collect();
        Some(PullRequest {
            title: answer.get("title")?.as_str()?.to_owned(),
            is_merged: answer.get("state")?.as_str()? == "MERGED",
            touches_plugin: paths?.iter().any(|path| is_in_plugin(path.as_bytes())),
        })
    };
    read().ok_or(FixedError::new("gh pr view returned unexpected JSON"))
}
