//! Reads a CHECK of a claims file: one read-only command out of a fixed list.

use std::ffi::OsStr;
use std::ops::RangeInclusive;
use std::path::{Path, PathBuf};

use crate::fs_safe::resolve_lenient;
use crate::proc::{EnvMap, SAFE_PATH, find_program};
use crate::safety::{FixedError, SafeLabel};

const NOT_ALLOWED: FixedError = FixedError::new(
    "not an allowed CHECK form: use a form from the table in references/claims.md, a QUOTE, or a JUDGEMENT line with \
     the claims refuter",
);
const BAD_FLAG: FixedError = FixedError::new(
    "a flag or argument this CHECK form doesn't allow: use a form from the table in references/claims.md, a QUOTE, or \
     a JUDGEMENT line with the claims refuter",
);
const READS_ITSELF: FixedError =
    FixedError::new("a CHECK can't read the body or the claims file, because the claim is in it");
const SAME_REFS: FixedError =
    FixedError::new("git merge-base --is-ancestor needs two different commits");

/// A command that a CHECK may be.
#[derive(Clone, Copy, Debug)]
#[non_exhaustive]
pub struct CheckForm {
    /// The words that the command starts with.
    pub lead: &'static [&'static str],
    /// The flags without a value. Short ones may be bundled, as in `-qF`.
    pub switches: &'static [&'static str],
    /// The flags that take the next word, or `--name=value`.
    pub options: &'static [&'static str],
    /// How many plain arguments the command takes.
    pub args: (usize, usize),
    option_ok: fn(&str, &str) -> bool,
    arg_ok: fn(&str) -> bool,
}

const ANY: usize = usize::MAX;
const VIEW_OPTIONS: &[&str] = &["-R", "--repo", "--json", "-q", "--jq"];

const fn form(
    lead: &'static [&'static str],
    switches: &'static [&'static str],
    options: &'static [&'static str],
    args: RangeInclusive<usize>,
) -> CheckForm {
    CheckForm {
        lead,
        switches,
        options,
        args: (*args.start(), *args.end()),
        option_ok: |_, _| true,
        arg_ok: |_| true,
    }
}

/// Every command that a CHECK may be.
pub const CHECK_FORMS: [CheckForm; 11] = [
    form(
        &["git", "grep"],
        &[
            "-q",
            "--quiet",
            "-F",
            "--fixed-strings",
            "-E",
            "--extended-regexp",
            "-P",
            "--perl-regexp",
            "-i",
            "--ignore-case",
            "-w",
            "--word-regexp",
            "-n",
            "--line-number",
            "-l",
            "--files-with-matches",
            "-c",
            "--count",
            "-I",
            "--untracked",
            "--cached",
        ],
        &["-e"],
        0..=ANY,
    ),
    form(&["git", "merge-base"], &["--is-ancestor"], &[], 2..=2),
    form(&["git", "cat-file"], &["-e", "-t", "-s"], &[], 1..=1),
    form(&["git", "ls-files"], &["--error-unmatch"], &[], 1..=ANY),
    form(
        &["git", "rev-parse"],
        &["-q", "--quiet", "--verify"],
        &[],
        1..=1,
    ),
    form(
        &["rg"],
        &[
            "-q",
            "--quiet",
            "-F",
            "--fixed-strings",
            "-i",
            "--ignore-case",
            "-s",
            "--case-sensitive",
            "-w",
            "--word-regexp",
            "-x",
            "--line-regexp",
            "-U",
            "--multiline",
            "--hidden",
            "-l",
            "--files-with-matches",
            "-c",
            "--count",
        ],
        &[
            "-e",
            "--regexp",
            "-g",
            "--glob",
            "-t",
            "--type",
            "-m",
            "--max-count",
        ],
        0..=ANY,
    ),
    CheckForm {
        option_ok: |name, value| !matches!(name, "-X" | "--method") || value == "GET",
        arg_ok: is_rest_path,
        ..form(
            &["gh", "api"],
            &["--paginate"],
            &["-q", "--jq", "-X", "--method"],
            1..=1,
        )
    },
    CheckForm {
        option_ok: repo_ok,
        arg_ok: is_number,
        ..form(
            &["gh", "issue", "view"],
            &["-c", "--comments"],
            VIEW_OPTIONS,
            1..=1,
        )
    },
    CheckForm {
        option_ok: repo_ok,
        arg_ok: is_number,
        ..form(
            &["gh", "pr", "view"],
            &["-c", "--comments"],
            VIEW_OPTIONS,
            1..=1,
        )
    },
    CheckForm {
        option_ok: repo_ok,
        arg_ok: |text| all_of(text, "._+-"),
        ..form(&["gh", "release", "view"], &[], VIEW_OPTIONS, 1..=1)
    },
    form(
        &["jq"],
        &[
            "-e",
            "--exit-status",
            "-r",
            "--raw-output",
            "-c",
            "--compact-output",
            "-s",
            "--slurp",
        ],
        &[],
        2..=ANY,
    ),
];

fn all_of(text: &str, extra: &str) -> bool {
    !text.is_empty()
        && text
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || extra.contains(c))
}

fn is_number(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit())
}

fn repo_ok(name: &str, value: &str) -> bool {
    !matches!(name, "-R" | "--repo")
        || value
            .split_once('/')
            .is_some_and(|(owner, repo)| all_of(owner, "._-") && all_of(repo, "._-"))
}

/// Accepts a REST path. GraphQL is refused, because its query can change something.
fn is_rest_path(text: &str) -> bool {
    let (path, query) = text.split_once('?').unwrap_or((text, ""));
    let first = path
        .trim_start_matches('/')
        .split('/')
        .next()
        .unwrap_or_default();
    all_of(path, "._~%{}/-")
        && !first.eq_ignore_ascii_case("graphql")
        && (query.is_empty() || all_of(query, "._~%{}=&,+-"))
}

/// A CHECK that may run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CheckArgv {
    program: PathBuf,
    args: Vec<String>,
    name: &'static str,
    form: &'static [&'static str],
    lead: usize,
}

impl CheckArgv {
    /// Returns the form's leading words, such as `git grep`.
    #[must_use]
    pub fn form(&self) -> String {
        self.form.join(" ")
    }

    /// Returns the full path of the program.
    #[must_use]
    pub fn program(&self) -> &Path {
        &self.program
    }

    /// Returns the arguments, with the words that turn off pagers and config files.
    #[must_use]
    pub fn args(&self) -> &[String] {
        &self.args
    }

    /// Returns the program's plain name, such as `git`.
    #[must_use]
    pub const fn name(&self) -> &'static str {
        self.name
    }

    /// Keeps the CHECK from reading the claim itself.
    ///
    /// A search of the body or the claims file always finds the claim, so it proves nothing. This refuses a CHECK that
    /// names one of the files, and takes them out of a search through a folder.
    ///
    /// # Errors
    ///
    /// Returns fixed text when the CHECK names one of the files.
    pub fn without_files(mut self, root: &Path, files: &[&Path]) -> Result<Self, FixedError> {
        let searches = self.name == "rg"
            || self.args[..self.lead]
                .last()
                .is_some_and(|word| word == "grep");
        if !searches && self.name != "jq" {
            return Ok(self);
        }
        let root = resolve_lenient(root);
        let files: Vec<PathBuf> = files
            .iter()
            .map(|file| resolve_lenient(&root.join(file)))
            .collect();
        let targets = &self.args[self.lead..];
        let names_file = targets.iter().any(|word| {
            // A flag such as `--glob=<path>` or a revision such as `HEAD:<path>` can name the file as well.
            let tail = word.rsplit(['=', ':']).next().unwrap_or_default();
            [word.as_str(), tail]
                .iter()
                .any(|text| !text.is_empty() && files.contains(&resolve_lenient(&root.join(text))))
        });
        if names_file {
            return Err(READS_ITSELF);
        }
        let end = self
            .args
            .iter()
            .position(|word| word == "--")
            .unwrap_or(self.args.len());
        for file in &files {
            let Some(inside) = file.strip_prefix(&root).ok().and_then(Path::to_str) else {
                // `rg <folder>` can search a folder outside the repository too.
                if self.name == "rg"
                    && self.args[self.lead..]
                        .iter()
                        .any(|word| file.starts_with(resolve_lenient(&root.join(word))))
                {
                    return Err(READS_ITSELF);
                }
                continue;
            };
            if self.name == "rg" {
                // The last matching glob wins, so this one goes after the CHECK's own globs.
                self.args
                    .insert(end, format!("--glob=!/{}", escape_glob(inside)));
            } else if self.name == "git" {
                self.args.push(format!(":(top,exclude,literal){inside}"));
            }
        }
        Ok(self)
    }
}

fn escape_glob(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    for ch in path.chars() {
        if "*?[]{}\\!".contains(ch) {
            out.push('\\');
        }
        out.push(ch);
    }
    out
}

/// Splits a command like Python's `shlex.split`. Returns `None` for an open quote.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::split_words;
///
/// assert_eq!(
///     split_words(r#"rg -q "two words" a\ b"#),
///     Some(["rg", "-q", "two words", "a b"].map(str::to_owned).to_vec())
/// );
/// ```
#[must_use]
pub fn split_words(command: &str) -> Option<Vec<String>> {
    split(command).map(|(words, _)| words)
}

/// Returns the words, and whether an operator stands outside quotes.
fn split(command: &str) -> Option<(Vec<String>, bool)> {
    let mut words = Vec::new();
    let mut word: Option<String> = None;
    let mut operator = false;
    let mut chars = command.chars();
    while let Some(ch) = chars.next() {
        match ch {
            ' ' | '\t' | '\r' | '\n' => words.extend(word.take()),
            '\'' => {
                let word = word.get_or_insert_default();
                loop {
                    match chars.next()? {
                        '\'' => break,
                        inner => word.push(inner),
                    }
                }
            }
            '"' => {
                let word = word.get_or_insert_default();
                loop {
                    match chars.next()? {
                        '"' => break,
                        '\\' => {
                            let next = chars.next()?;
                            if !matches!(next, '"' | '\\') {
                                word.push('\\');
                            }
                            word.push(next);
                        }
                        inner => word.push(inner),
                    }
                }
            }
            '\\' => word.get_or_insert_default().push(chars.next()?),
            _ => {
                operator |= "|&;<>()".contains(ch);
                word.get_or_insert_default().push(ch);
            }
        }
    }
    words.extend(word);
    Some((words, operator))
}

/// Reads a CHECK that is one of [`CHECK_FORMS`].
///
/// The program comes from [`SAFE_PATH`], so a program in the repository can't stand in for it.
///
/// # Errors
///
/// Returns the fixed reason that the CHECK is refused.
pub fn check_argv(command: &str) -> Result<CheckArgv, FixedError> {
    if command.contains("$(") || command.contains(['`', '\n']) {
        return Err(FixedError::new(
            "a CHECK can't hold a substitution or a line break",
        ));
    }
    let (words, operator) =
        split(command).ok_or_else(|| FixedError::new("a CHECK must parse as shell words"))?;
    let only_operators =
        |word: &String| !word.is_empty() && word.chars().all(|c| "|&;<>()".contains(c));
    if operator || words.iter().any(only_operators) {
        return Err(FixedError::new(
            "a CHECK is one command: no pipe, list or redirection",
        ));
    }
    let form = CHECK_FORMS
        .iter()
        .find(|form| {
            words.len() >= form.lead.len() && form.lead.iter().zip(&words).all(|(a, b)| a == b)
        })
        .ok_or(NOT_ALLOWED)?;
    let rest = &words[form.lead.len()..];
    let values = plain_args(form, rest).ok_or(BAD_FLAG)?;
    if form.lead == ["git", "merge-base"] && values[0] == values[1] {
        return Err(SAME_REFS);
    }
    let name = form.lead[0];
    let program = find_program(name, OsStr::new(SAFE_PATH)).ok_or_else(|| {
        SafeLabel::new(name).map_or(NOT_ALLOWED, |name| {
            FixedError::labelled("", &name, " is not installed on the system PATH")
        })
    })?;
    let config: &[&str] = match name {
        "git" => &["--no-pager", "-c", "core.fsmonitor=false"],
        "rg" => &["--no-config"],
        _ => &[],
    };
    let mut argv: Vec<String> = config
        .iter()
        .chain(&form.lead[1..])
        .map(|&word| word.to_owned())
        .collect();
    let lead = argv.len();
    argv.extend(rest.iter().cloned());
    Ok(CheckArgv {
        program,
        args: argv,
        name,
        form: form.lead,
        lead,
    })
}

/// Returns the plain arguments, or `None` when a flag or an argument is not allowed.
fn plain_args<'a>(form: &CheckForm, words: &'a [String]) -> Option<Vec<&'a str>> {
    let mut args = Vec::new();
    let mut rest = words.iter().map(String::as_str);
    while let Some(word) = rest.next() {
        if word == "--" {
            args.extend(rest);
            break;
        }
        if !word.starts_with('-') || word.len() == 1 {
            args.push(word);
            continue;
        }
        let (name, attached) = match word.split_once('=') {
            Some((name, value)) if word.starts_with("--") => (name, Some(value)),
            _ => (word, None),
        };
        if form.options.contains(&name) {
            let value = attached.or_else(|| rest.next())?;
            if !(form.option_ok)(name, value) {
                return None;
            }
            continue;
        }
        let is_bundle = !word.starts_with("--")
            && word[1..]
                .chars()
                .all(|c| form.switches.contains(&&*format!("-{c}")));
        if attached.is_some() || !(form.switches.contains(&word) || is_bundle) {
            return None;
        }
    }
    let (least, most) = form.args;
    let fits = (least..=most).contains(&args.len()) && args.iter().all(|arg| (form.arg_ok)(arg));
    fits.then_some(args)
}

/// Returns the small environment that a CHECK runs with.
///
/// It has no pager, no system Git config and no lazy fetch. Only `gh` gets the variables that sign it in.
#[must_use]
pub fn check_env(program: &str, env: &EnvMap) -> EnvMap {
    let mut out: EnvMap = [
        ("PATH", SAFE_PATH),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_NO_LAZY_FETCH", "1"),
        ("GIT_PAGER", "cat"),
        ("PAGER", "cat"),
        ("GIT_TERMINAL_PROMPT", "0"),
    ]
    .into_iter()
    .map(|(name, value)| (name.into(), value.into()))
    .collect();
    let mut keep = vec!["HOME", "LANG"];
    if program == "gh" {
        keep.extend([
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_HOST",
            "GH_CONFIG_DIR",
            "XDG_CONFIG_HOME",
        ]);
        for (name, value) in [
            ("GH_PAGER", "cat"),
            ("GH_PROMPT_DISABLED", "1"),
            ("GH_NO_UPDATE_NOTIFIER", "1"),
            ("GH_SPINNER_DISABLED", "1"),
        ] {
            out.insert(name.into(), value.into());
        }
    }
    for name in keep {
        if let Some(value) = env.get(OsStr::new(name)).filter(|value| !value.is_empty()) {
            out.insert(name.into(), value.clone());
        }
    }
    out
}
