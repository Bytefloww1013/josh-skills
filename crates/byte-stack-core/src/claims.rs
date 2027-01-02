//! Checks that every fact in an issue, a pull request or a comment has a claim that proves it.
//!
//! [`facts`] finds the facts in a text. [`parse_claims`] reads the claims file beside the body, and
//! [`ClaimsChecker::check`] runs its checks. A result never repeats a claim's text, its command or the output.

use std::collections::{BTreeSet, HashMap};
use std::ffi::OsString;
use std::fmt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use crate::fs_safe::{resolve_lenient, sha256_hex};
use crate::json::{Layout, Style, dumps};
use crate::proc::{Call, EnvMap, Runner, time_limit};
use crate::report::json_block;
use crate::rx::{Rx, is_printable, is_space, lines, rx, strip, unix_line_ends};
use crate::safety::FixedError;
use crate::shell::{CheckArgv, check_argv, check_env};

/// How long one CHECK may run, unless `CLAIMS_CHECK_TIMEOUT` says otherwise.
pub const CHECK_TIMEOUT: Duration = Duration::from_secs(30);
/// How long all the CHECKs of a file may run together.
pub const CHECK_BUDGET: Duration = Duration::from_secs(240);
/// With less time than this left, no further CHECK starts.
const LEAST_TIME: Duration = Duration::from_secs(1);
const MAX_SHOWN: usize = 80;
/// Stands for a text that the engine can't search. No claim covers it.
const UNREADABLE: &str = "text that the checker can't read";

macro_rules! unit_end {
    () => {
        r#"(?:\z|[\s,;:)\]}!?'"`‘’“”]|\.(?![\w.]))"#
    };
}
macro_rules! unit_body {
    () => {
        r"(?:(?:%|[muµμn]?s|[KMG]i?B)(?:/(?:s|ms|op|req|sec|call|iter))?|[x×])"
    };
}
macro_rules! version_body {
    () => {
        r"(?<![\w.])v?\d+(?:\.\d+)+(?:-[0-9A-Za-z][0-9A-Za-z.]*(?!\.))?"
    };
}
// A word after any number of dots continues the identifier.
macro_rules! version_end {
    () => {
        r"(?!\.*\w)"
    };
}

rx! { PORT = r"\A:\d" }
rx! { URL = r#"https?://[^\s<>()\[\]{}"'`]+"# }
rx! { PLACE = r"(?<![\w./-])([\w./-]*[\w-]\.([A-Za-z]\w*)):(\d+)\b" }
rx! {
    /// A file without an extension in a folder, such as `.github/CODEOWNERS:9`. Each part has a letter.
    FOLDER_PLACE = r"(?<![\w./-])(?:(?=[\w.-]*[A-Za-z])[\w.-]+/)+(?=[\w.-]*[A-Za-z])[\w.-]+:\d+\b"
}
rx! {
    /// A plain name such as `Makefile:8`. It counts only when the checkout tracks a file of that name.
    BARE_PLACE = r"(?<![\w./-])([\w.-]+):\d+\b"
}
rx! { ADVISORY = r"(?i)\b(?:RUSTSEC-\d{4}-\d{4}|CVE-\d{4}-\d{4,}|GHSA(?:-[0-9a-z]{4}){3})\b" }
rx! {
    /// Group 1 is a unit right after the number. The second end of a range needs its own unit, even for an integer.
    VERSION = concat!(
        version_body!(), "(?:(?= ?(", unit_body!(), r"(?:(?:[-–]|\.\.)\d+(?:\.\d+)? ?", unit_body!(), ")?",
        unit_end!(), "))|", version_end!(), ")"
    )
}
rx! { SHA = r"(?<![\w-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-])" }
rx! { ISSUE_REF = r"(?<![\w&#/])#\d+\b" }
rx! { CROSS_REF = r"(?<![\w./-])[\w.-]+/[\w.-]+#\d+\b" }
rx! { DECIMAL = r"\A\d+\.\d+\z" }
rx! { DOTTED_NAME = r"\A[\w./-]*[\w-]\.[A-Za-z]\w*\z" }

/// Endings of a host name, so that `example.com:443` is no `path:line`.
const HOST_SUFFIXES: [&str; 11] = [
    "com",
    "org",
    "net",
    "io",
    "dev",
    "app",
    "ai",
    "local",
    "localhost",
    "internal",
    "lan",
];

/// The kinds of facts that need a claim, in the order in which they are looked for.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum FactKind {
    /// A web address.
    Url,
    /// A place in a file, such as `src/lib.rs:12`.
    PathLine,
    /// A RUSTSEC, CVE or GHSA id.
    Advisory,
    /// A version number.
    Version,
    /// A commit SHA.
    Sha,
    /// An issue or pull request, such as `#12` or `owner/repo#12`.
    IssueRef,
}

impl FactKind {
    /// The kinds that count in a text on the command line.
    pub const INLINE: [Self; 5] = [
        Self::Url,
        Self::PathLine,
        Self::Advisory,
        Self::Version,
        Self::Sha,
    ];
    /// The kinds that count in a body file.
    pub const FILE: [Self; 6] = [
        Self::Url,
        Self::PathLine,
        Self::Advisory,
        Self::Version,
        Self::Sha,
        Self::IssueRef,
    ];

    /// Returns the kind's name in a message.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Url => "url",
            Self::PathLine => "path:line",
            Self::Advisory => "advisory",
            Self::Version => "version",
            Self::Sha => "sha",
            Self::IssueRef => "#N",
        }
    }
}

impl fmt::Display for FactKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// A fact in a text.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct Fact {
    /// What it is.
    pub kind: FactKind,
    /// The whole token. Print [`Fact::shown`] instead.
    pub text: String,
}

impl Fact {
    /// Returns the fact in a form that is safe to print: at most 80 characters, and a URL without its user, its query
    /// and its fragment.
    #[must_use]
    pub fn shown(&self) -> String {
        let text = match self.kind {
            FactKind::Url => bare_url(&self.text),
            _ => self.text.clone(),
        };
        let text: Vec<char> = text
            .chars()
            .filter(|ch| is_printable(ch.encode_utf8(&mut [0; 4])))
            .collect();
        if text.len() <= MAX_SHOWN {
            text.into_iter().collect()
        } else {
            text[..MAX_SHOWN - 3].iter().collect::<String>() + "..."
        }
    }
}

fn bare_url(url: &str) -> String {
    let Some((scheme, rest)) = url.split_once("://") else {
        return "a URL".to_owned();
    };
    let end = rest.find(['?', '#']).unwrap_or(rest.len());
    let (host, path) = match rest[..end].find('/') {
        Some(at) => rest[..end].split_at(at),
        None => (&rest[..end], ""),
    };
    let host = host.rsplit('@').next().unwrap_or_default();
    let host = host.split(':').next().unwrap_or_default().to_lowercase();
    format!("{scheme}://{host}{path}")
}

/// Finds each fact of the wanted kinds, once, kind by kind.
///
/// `names` holds the names that [`ClaimsChecker::place_names`] returns, so that `Makefile:8` counts as a place.
///
/// # Examples
///
/// ```
/// use byte_stack_core::claims::{FactKind, facts};
///
/// let found = facts("Fixed in 1.4.2, see src/lib.rs:12.", &FactKind::FILE, &Default::default());
/// let text: Vec<&str> = found.iter().map(|fact| fact.text.as_str()).collect();
/// assert_eq!(text, ["src/lib.rs:12", "1.4.2"]);
/// ```
#[must_use]
pub fn facts(text: &str, kinds: &[FactKind], names: &BTreeSet<String>) -> Vec<Fact> {
    let mut finder = Finder {
        text: text.to_owned(),
        kinds,
        seen: BTreeSet::new(),
        found: Vec::new(),
    };
    finder.take(FactKind::Url, &URL, |_, _| true);
    finder.take(FactKind::PathLine, &PLACE, |_, groups| {
        groups[0].contains('/') || !HOST_SUFFIXES.contains(&&*groups[1].to_lowercase())
    });
    finder.take(FactKind::PathLine, &FOLDER_PLACE, |_, _| true);
    finder.take(FactKind::PathLine, &BARE_PLACE, |_, groups| {
        names.contains(groups[0])
    });
    finder.take(FactKind::Advisory, &ADVISORY, |_, _| true);
    finder.take(FactKind::Version, &VERSION, |context, groups| {
        // Only a plain decimal such as `1.5 ms` can be a measurement.
        let measures = !groups[0].is_empty() && DECIMAL.is_match(context.token, false);
        !measures && !PORT.is_match(context.after, false)
    });
    finder.take(FactKind::Sha, &SHA, |_, _| true);
    finder.take(FactKind::IssueRef, &CROSS_REF, |_, _| true);
    finder.take(FactKind::IssueRef, &ISSUE_REF, |_, _| true);
    finder.found
}

/// A match with the text after it.
struct Context<'a> {
    token: &'a str,
    after: &'a str,
}

struct Finder<'a> {
    text: String,
    kinds: &'a [FactKind],
    seen: BTreeSet<(FactKind, String)>,
    found: Vec<Fact>,
}

impl Finder<'_> {
    /// Collects the matches of one pattern and blanks them, so that no later pattern matches inside one.
    fn take(
        &mut self,
        kind: FactKind,
        pattern: &Rx,
        keep: impl Fn(&Context<'_>, [&str; 2]) -> bool,
    ) {
        let Some(matches) = pattern.all_groups(&self.text) else {
            self.push(kind, UNREADABLE.to_owned());
            return;
        };
        let text = std::mem::take(&mut self.text);
        let mut masked = String::with_capacity(text.len());
        let mut last = 0;
        for groups in matches {
            let group = |n: usize| groups.get(n).cloned().flatten();
            let Some(span) = group(0) else { continue };
            let part = |n| group(n).map_or("", |span| &text[span]);
            let context = Context {
                token: &text[span.clone()],
                after: &text[span.end..],
            };
            if !keep(&context, [part(1), part(2)]) {
                continue;
            }
            let token = match kind {
                FactKind::Url => context
                    .token
                    .trim_end_matches(['.', ',', ';', ':', '!', '?']),
                _ => context.token,
            };
            self.push(kind, token.to_owned());
            masked.push_str(&text[last..span.start]);
            masked.extend(std::iter::repeat_n(' ', span.len()));
            last = span.end;
        }
        masked.push_str(&text[last..]);
        self.text = masked;
    }

    fn push(&mut self, kind: FactKind, text: String) {
        if self.kinds.contains(&kind) && self.seen.insert((kind, text.clone())) {
            self.found.push(Fact { kind, text });
        }
    }
}

/// What one line of a claims file says.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Statement {
    /// `CLAIM <text> || CHECK <command>`: the command must exit with 0.
    Check {
        /// The claim.
        text: String,
        /// The command.
        command: String,
    },
    /// `QUOTE <path>:<line> || TEXT <text>`: the file has this text at this line.
    Quote {
        /// The file, from the top of the checkout.
        path: String,
        /// The line where the text starts, from 1.
        line: usize,
        /// The text.
        quote: String,
    },
    /// `JUDGEMENT <text>`: the claims refuter must uphold it.
    Judgement(String),
    /// `PROPOSED <token>`: a target, not a fact.
    Proposed(String),
}

impl Statement {
    /// Returns the word that starts the line.
    #[must_use]
    pub const fn keyword(&self) -> &'static str {
        match self {
            Self::Check { .. } => "CLAIM",
            Self::Quote { .. } => "QUOTE",
            Self::Judgement(_) => "JUDGEMENT",
            Self::Proposed(_) => "PROPOSED",
        }
    }
}

/// One line of a claims file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Claim {
    /// The line in the claims file, from 1.
    pub line: usize,
    /// The whole line. The facts in it are the ones that it covers.
    pub source: String,
    /// What it says.
    pub statement: Statement,
}

fn numbered(before: &'static str, n: usize, after: &'static str) -> FixedError {
    FixedError::counted(before, i64::try_from(n).unwrap_or(i64::MAX), after)
}

/// Reads a claims file. Returns the claims and the problems, which name a line but never its content.
///
/// # Examples
///
/// ```
/// use byte_stack_core::claims::parse_claims;
///
/// let (claims, problems) = parse_claims("PROPOSED 2.0.0\nPROPOSED #12\n", &Default::default());
/// assert_eq!(claims.len(), 1);
/// // An issue exists or it doesn't, so it is never a target.
/// assert_eq!(problems.len(), 1);
/// ```
#[must_use]
pub fn parse_claims(text: &str, names: &BTreeSet<String>) -> (Vec<Claim>, Vec<FixedError>) {
    let entries: Vec<(usize, &str)> = lines(text)
        .into_iter()
        .enumerate()
        .map(|(at, line)| (at + 1, strip(line)))
        .filter(|(_, line)| !line.is_empty())
        .collect();
    match entries.as_slice() {
        [] => {
            let empty = "the claims file is empty: write NO CLAIMS when the title and body hold no checkable token";
            return (Vec::new(), vec![FixedError::new(empty)]);
        }
        [(_, "NO CLAIMS")] => return (Vec::new(), Vec::new()),
        _ => {}
    }
    let mut claims = Vec::new();
    let mut problems = Vec::new();
    for (n, line) in entries {
        match parse_statement(line, names) {
            Ok(statement) => claims.push(Claim {
                line: n,
                source: line.to_owned(),
                statement,
            }),
            Err(why) => problems.push(numbered("claims line ", n, why)),
        }
    }
    (claims, problems)
}

fn parse_statement(line: &str, names: &BTreeSet<String>) -> Result<Statement, &'static str> {
    if line == "NO CLAIMS" {
        return Err(": NO CLAIMS must be the file's only line");
    }
    let (keyword, rest) = line.split_once(is_space).unwrap_or((line, ""));
    let rest = strip(rest);
    if rest.is_empty() || !matches!(keyword, "CLAIM" | "QUOTE" | "JUDGEMENT" | "PROPOSED") {
        return Err(": not CLAIM, QUOTE, JUDGEMENT, PROPOSED or NO CLAIMS");
    }
    match keyword {
        "CLAIM" => rest
            .split_once(" || CHECK ")
            .map(|(text, command)| (strip(text), strip(command)))
            .filter(|(text, command)| !text.is_empty() && !command.is_empty())
            .map(|(text, command)| Statement::Check {
                text: text.to_owned(),
                command: command.to_owned(),
            })
            .ok_or(": CLAIM needs `CLAIM <text> || CHECK <command>`"),
        "QUOTE" => {
            parse_quote(rest).ok_or(": QUOTE needs `QUOTE <path>:<line> || TEXT <exact text>`")
        }
        "PROPOSED" => {
            let found = facts(rest, &FactKind::FILE, names);
            match found.as_slice() {
                [fact] if fact.text == rest => match fact.kind {
                    FactKind::PathLine | FactKind::Sha | FactKind::IssueRef => Err(
                        ": PROPOSED can't name a path:line, a commit SHA or a #N: prove it with a CHECK or a QUOTE",
                    ),
                    FactKind::Url | FactKind::Advisory | FactKind::Version => {
                        Ok(Statement::Proposed(rest.to_owned()))
                    }
                },
                _ => Err(": PROPOSED takes exactly one covered token and nothing else"),
            }
        }
        _ => Ok(Statement::Judgement(rest.to_owned())),
    }
}

fn parse_quote(rest: &str) -> Option<Statement> {
    let (place, quote) = rest.split_once(" || TEXT ")?;
    let (path, line) = strip(place).rsplit_once(':')?;
    let quote = strip(quote);
    let valid = !path.is_empty()
        && !path.contains(is_space)
        && !line.is_empty()
        && line.bytes().all(|b| b.is_ascii_digit())
        && !quote.is_empty();
    valid.then_some(())?;
    Some(Statement::Quote {
        path: path.to_owned(),
        line: line.parse().ok()?,
        quote: quote.to_owned(),
    })
}

/// Returns the text with each run of blanks as one space, and none at the ends.
#[must_use]
pub fn squash(text: &str) -> String {
    let words: Vec<&str> = text
        .split(is_space)
        .filter(|word| !word.is_empty())
        .collect();
    words.join(" ")
}

/// Reports whether a file's text has the quote, word for word, starting on this line.
///
/// The quote may start inside its line and go on over later lines, and it doesn't matter where either text wraps.
#[must_use]
pub fn quote_found(quote: &str, line: usize, text: &str) -> bool {
    let wanted = squash(quote);
    let Some(skip) = line.checked_sub(1).filter(|_| !wanted.is_empty()) else {
        return false;
    };
    let mut rest = text.split('\n').skip(skip).map(squash);
    let Some(mut window) = rest.next() else {
        return false;
    };
    let start = window.len();
    for next in rest {
        if window.len() > start + wanted.len() {
            break;
        }
        if !next.is_empty() {
            if !window.is_empty() {
                window.push(' ');
            }
            window.push_str(&next);
        }
    }
    window.find(&wanted).is_some_and(|at| at < start)
}

/// Returns the text of a file in the checkout, or `None` for a missing file, one outside the checkout and anything that
/// is no regular file.
#[must_use]
pub fn read_in_repo(root: &Path, file: &str) -> Option<String> {
    let path = Path::new(file);
    if file.is_empty() || file.contains('\0') || path.is_absolute() {
        return None;
    }
    // A drive letter, as in `C:\x`, names no file in the checkout.
    if file.as_bytes().get(1) == Some(&b':') && file.as_bytes()[0].is_ascii_alphabetic() {
        return None;
    }
    let root = root.canonicalize().ok()?;
    let target = root.join(path).canonicalize().ok()?;
    if !target.starts_with(&root) || !target.is_file() {
        return None;
    }
    let bytes = std::fs::read(target).ok()?;
    Some(unix_line_ends(String::from_utf8_lossy(&bytes).into_owned()))
}

/// The title and the body of a post.
#[derive(Clone, Copy, Debug, Default)]
pub struct Post<'a> {
    /// The title, or an empty text for a comment.
    pub title: &'a str,
    /// The body.
    pub body: &'a str,
}

/// Returns the digest that ties a verdict to a title, a body and a claim. An edit to any of them changes it.
#[must_use]
pub fn digest(post: Post<'_>, claim: &str) -> String {
    let style = Style {
        layout: Layout::Spaced,
        sort_keys: false,
        unicode: false,
    };
    let text = dumps(&json!([post.title, post.body, claim]), style);
    sha256_hex(text.as_bytes())[..16].to_owned()
}

/// A verdict of the claims refuter.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Verdict {
    /// Its place in the list, from 0.
    pub index: usize,
    /// The [`digest`] of the claim.
    pub digest: String,
    /// Whether the claim holds.
    pub upheld: bool,
}

/// Reads the verdict list of a claims-refuter report. Returns the verdicts and the problems.
#[must_use]
pub fn parse_verdicts(report: &str) -> (Vec<Verdict>, Vec<FixedError>) {
    let fail = |why| (Vec::new(), vec![FixedError::new(why)]);
    let data = match json_block(report).map(serde_json::from_str::<Value>) {
        None => return fail("no ```json verdict list"),
        Some(Err(_)) => return fail("the verdict list isn't JSON"),
        Some(Ok(Value::Array(data))) if data.is_empty() => {
            return fail("the verdict list is empty");
        }
        Some(Ok(Value::Array(data))) => data,
        Some(Ok(_)) => return fail("the verdict list isn't a JSON list"),
    };
    let mut seen: HashMap<String, bool> = HashMap::new();
    let mut verdicts = Vec::new();
    let mut problems = Vec::new();
    for (n, entry) in data.iter().enumerate() {
        match parse_verdict(n, entry) {
            Err(why) => problems.push(why),
            Ok(verdict)
                if *seen.entry(verdict.digest.clone()).or_insert(verdict.upheld)
                    != verdict.upheld =>
            {
                problems.push(numbered(
                    "entry ",
                    n,
                    ": conflicts with an earlier verdict for the same claim",
                ));
            }
            Ok(verdict) => verdicts.push(verdict),
        }
    }
    (verdicts, problems)
}

fn parse_verdict(n: usize, entry: &Value) -> Result<Verdict, FixedError> {
    let text = |name: &str| entry.get(name).and_then(Value::as_str);
    if entry.get("index").and_then(Value::as_u64) != u64::try_from(n).ok() {
        return Err(numbered("entry ", n, ": index isn't ").joined(&numbered("", n, "")));
    }
    let digest = text("digest")
        .filter(|digest| {
            digest.len() == 16
                && digest
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        })
        .ok_or_else(|| numbered("entry ", n, ": no claim digest"))?;
    let upheld = match text("verdict") {
        Some("upheld") => true,
        Some("refuted") => false,
        _ => return Err(numbered("entry ", n, ": verdict isn't upheld or refuted")),
    };
    if text("evidence").is_none_or(|evidence| strip(evidence).is_empty()) {
        return Err(numbered("entry ", n, ": no evidence"));
    }
    Ok(Verdict {
        index: n,
        digest: digest.to_owned(),
        upheld,
    })
}

/// Lists what is wrong with a claims-refuter report, each refuted claim included.
#[must_use]
pub fn refuter_problems(report: &str) -> Vec<FixedError> {
    let (verdicts, mut problems) = parse_verdicts(report);
    problems.extend(
        verdicts
            .iter()
            .filter(|verdict| !verdict.upheld)
            .map(|verdict| {
                numbered(
                    "entry ",
                    verdict.index,
                    ": refuted, so that claim can't be posted",
                )
            }),
    );
    problems
}

/// Returns the claims that the refuter must judge, as a JSON list with `index`, `claim` and `digest`.
#[must_use]
pub fn judgements(post: Post<'_>, claims_text: &str) -> Value {
    let (claims, _) = parse_claims(claims_text, &BTreeSet::new());
    claims
        .iter()
        .filter_map(|claim| match &claim.statement {
            Statement::Judgement(text) => Some(text),
            _ => None,
        })
        .enumerate()
        .map(|(n, text)| json!({"index": n, "claim": text, "digest": digest(post, text)}))
        .collect()
}

/// What became of one claim.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ClaimResult {
    /// The line in the claims file.
    pub line: usize,
    /// The word that starts the line.
    pub keyword: &'static str,
    /// The form of its CHECK, such as `git grep`.
    pub form: Option<String>,
    /// Why it did not pass.
    pub why: Option<FixedError>,
}

/// The result of a check. Nothing in it repeats a claim, a command or a program's output.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CheckResult {
    /// One result for each claim that could be read.
    pub claims: Vec<ClaimResult>,
    /// The facts that no claim covers, in the form of [`Fact::shown`].
    pub uncovered: Vec<Fact>,
    /// What is wrong with the claims file or the refuter's report.
    pub problems: Vec<FixedError>,
}

impl CheckResult {
    /// Reports whether every claim passed and every fact is covered.
    #[must_use]
    pub fn is_ok(&self) -> bool {
        self.problems.is_empty()
            && self.uncovered.is_empty()
            && self.claims.iter().all(|claim| claim.why.is_none())
    }

    /// Returns one line for each failure, at most `limit`, and then how many more there are.
    #[must_use]
    pub fn describe(&self, limit: usize) -> Vec<String> {
        let mut out: Vec<String> = self.problems.iter().map(ToString::to_string).collect();
        for claim in &self.claims {
            if let Some(why) = &claim.why {
                let what = match &claim.form {
                    Some(form) => format!("CHECK ({form})"),
                    None => claim.keyword.to_owned(),
                };
                out.push(format!(
                    "claims line {}: {what} did not pass: {why}",
                    claim.line
                ));
            }
        }
        out.extend(self.uncovered.iter().map(|fact| {
            format!(
                "uncovered {} `{}`: add a claim line that names it, or PROPOSED for a target",
                fact.kind, fact.text
            )
        }));
        let more = out.len().saturating_sub(limit);
        out.truncate(limit);
        if more > 0 {
            out.push(format!("and {more} more"));
        }
        out
    }

    /// Returns the result as JSON.
    #[must_use]
    pub fn to_json(&self) -> Value {
        let claims: Vec<Value> = self
            .claims
            .iter()
            .map(|claim| {
                json!({
                    "line": claim.line,
                    "kind": claim.keyword,
                    "form": claim.form,
                    "ok": claim.why.is_none(),
                    "why": claim.why.as_ref().map(FixedError::message),
                })
            })
            .collect();
        let uncovered: Vec<Value> = self
            .uncovered
            .iter()
            .map(|fact| json!({"kind": fact.kind.as_str(), "token": fact.text}))
            .collect();
        let problems: Vec<&str> = self.problems.iter().map(FixedError::message).collect();
        json!({"ok": self.is_ok(), "claims": claims, "uncovered": uncovered, "problems": problems})
    }
}

/// The files of a check.
#[derive(Clone, Copy, Debug)]
pub struct CheckInput<'a> {
    /// The title and the body.
    pub post: Post<'a>,
    /// The text of the claims file.
    pub claims: &'a str,
    /// The claims-refuter report, when there is one.
    pub verdicts: Option<&'a str>,
    /// Where the body and the claims file are. A CHECK that searches them would find the claim itself.
    pub files: &'a [&'a Path],
}

/// CHECK commands that already passed, each with the folder it ran in.
///
/// Pass one to [`ClaimsChecker::check_with`] or [`ClaimsChecker::check_body_file_with`] while
/// checking several readings of one command, then drop it before the next command so later file
/// changes are not hidden.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct PassedChecks {
    seen: BTreeSet<CheckKey>,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct CheckKey {
    root: PathBuf,
    program: &'static str,
    args: Vec<String>,
}

impl CheckKey {
    fn new(root: &Path, check: &CheckArgv) -> Self {
        Self {
            root: root.to_path_buf(),
            program: check.name(),
            args: check.args().to_vec(),
        }
    }
}

impl PassedChecks {
    /// Starts with no remembered CHECKs.
    #[must_use]
    pub const fn new() -> Self {
        Self {
            seen: BTreeSet::new(),
        }
    }
}

/// Runs the checks of a claims file.
#[derive(Clone, Debug)]
pub struct ClaimsChecker {
    runner: Runner,
    env: EnvMap,
    timeout: Duration,
    budget: Duration,
}

impl ClaimsChecker {
    /// Makes a checker with the usual limits. `CLAIMS_CHECK_TIMEOUT` in `env` sets the seconds for one CHECK.
    #[must_use]
    pub fn new(runner: Runner, env: &EnvMap) -> Self {
        Self {
            runner,
            timeout: time_limit(env, "CLAIMS_CHECK_TIMEOUT", CHECK_TIMEOUT),
            env: env.clone(),
            budget: CHECK_BUDGET,
        }
    }

    /// Sets how long all the CHECKs may run together.
    #[must_use]
    pub const fn with_budget(mut self, budget: Duration) -> Self {
        self.budget = budget;
        self
    }

    /// Runs a Git command with the same protection as a CHECK.
    fn git(&self, args: &[&str], cwd: &Path) -> Option<String> {
        let words = ["--no-pager", "-c", "core.fsmonitor=false"]
            .iter()
            .chain(args)
            .copied();
        let call = Call::new("git", words, check_env("git", &self.env), CHECK_TIMEOUT)
            .safe_lookup()
            .cwd(cwd);
        let output = self
            .runner
            .run(&call)
            .ok()
            .filter(crate::proc::Output::success)?;
        Some(output.stdout_text())
    }

    /// Returns the top of the checkout around a folder, or the folder itself outside Git.
    #[must_use]
    pub fn repo_root(&self, start: &Path) -> PathBuf {
        let top = self
            .git(&["rev-parse", "--show-toplevel"], start)
            .unwrap_or_default();
        let top = strip(&top);
        resolve_lenient(if top.is_empty() {
            start
        } else {
            Path::new(top)
        })
    }

    /// Returns the names of the tracked files without an extension, such as `Makefile`.
    #[must_use]
    pub fn place_names(&self, root: &Path) -> BTreeSet<String> {
        self.git(&["ls-files", "-z"], root)
            .unwrap_or_default()
            .split('\0')
            .filter_map(|path| path.rsplit('/').next())
            .filter(|name| !name.is_empty() && !DOTTED_NAME.is_match(name, false))
            .map(str::to_owned)
            .collect()
    }

    /// Checks the claims of a post.
    ///
    /// Every CHECK is read before the first one runs. When one is refused, none runs.
    #[must_use]
    pub fn check(&self, input: CheckInput<'_>, root: &Path) -> CheckResult {
        self.check_inner(input, root, None)
    }

    /// Checks the claims of a post, skipping any CHECK that already passed in `passed` for the
    /// same folder and recording each CHECK that passes.
    ///
    /// Every CHECK is still parsed and checked against `input.files` before any CHECK runs, and
    /// quotes, judgements and uncovered facts are always checked for `input.post`.
    #[must_use]
    pub fn check_with(
        &self,
        input: CheckInput<'_>,
        root: &Path,
        passed: &mut PassedChecks,
    ) -> CheckResult {
        self.check_inner(input, root, Some(passed))
    }

    fn check_inner(
        &self,
        input: CheckInput<'_>,
        root: &Path,
        mut passed: Option<&mut PassedChecks>,
    ) -> CheckResult {
        let names = self.place_names(root);
        let (claims, mut problems) = parse_claims(input.claims, &names);
        let has_judgement = claims
            .iter()
            .any(|claim| matches!(claim.statement, Statement::Judgement(_)));
        let mut upheld = BTreeSet::new();
        if let Some(report) = input.verdicts.filter(|_| has_judgement) {
            let (verdicts, faults) = parse_verdicts(report);
            if faults.is_empty() {
                upheld.extend(
                    verdicts
                        .into_iter()
                        .filter(|verdict| verdict.upheld)
                        .map(|verdict| verdict.digest),
                );
            }
            let prefix = FixedError::new("claims-refuter report: ");
            problems.extend(faults.iter().map(|fault| prefix.clone().joined(fault)));
        }
        let prepared: Vec<Option<Result<CheckArgv, FixedError>>> = claims
            .iter()
            .map(|claim| match &claim.statement {
                Statement::Check { command, .. } => Some(
                    check_argv(command).and_then(|check| check.without_files(root, input.files)),
                ),
                _ => None,
            })
            .collect();
        let refused = prepared.iter().flatten().any(Result::is_err);
        let resolved_root = passed.as_ref().map(|_| resolve_lenient(root));
        let started = Instant::now();
        let results = claims
            .iter()
            .zip(prepared)
            .map(|(claim, check)| {
                let form = check
                    .as_ref()
                    .and_then(|check| Some(check.as_ref().ok()?.form()));
                let why = match (&claim.statement, check) {
                    (_, Some(Err(why))) => Some(why),
                    (_, Some(Ok(_))) if refused => Some(FixedError::new(
                        "not run: another CHECK in this file is refused",
                    )),
                    (_, Some(Ok(check))) => self.run_remembered(
                        &check,
                        root,
                        started,
                        passed.as_deref_mut(),
                        resolved_root.as_deref(),
                    ),
                    (Statement::Quote { path, .. }, None)
                        if input.files.iter().any(|file| {
                            resolve_lenient(&root.join(file)) == resolve_lenient(&root.join(path))
                        }) =>
                    {
                        Some(FixedError::new(
                            "a QUOTE can't cite the body or the claims file",
                        ))
                    }
                    (Statement::Quote { path, line, quote }, None) => {
                        match read_in_repo(root, path) {
                            None => Some(FixedError::new(
                                "the cited path is not a readable file in the checkout",
                            )),
                            Some(text) => (!quote_found(quote, *line, &text))
                                .then_some(FixedError::new("the text is not at the cited line")),
                        }
                    }
                    (Statement::Judgement(text), None) => {
                        (!upheld.contains(&digest(input.post, text))).then_some(FixedError::new(
                            "no upheld claims-refuter verdict for this title, body and claim",
                        ))
                    }
                    (Statement::Check { .. } | Statement::Proposed(_), None) => None,
                };
                ClaimResult {
                    line: claim.line,
                    keyword: claim.statement.keyword(),
                    form,
                    why,
                }
            })
            .collect();
        CheckResult {
            claims: results,
            uncovered: uncovered(input.post, &claims, &names),
            problems,
        }
    }

    /// Runs a CHECK unless `passed` already holds an equal one for `resolved_root`.
    fn run_remembered(
        &self,
        check: &CheckArgv,
        root: &Path,
        started: Instant,
        passed: Option<&mut PassedChecks>,
        resolved_root: Option<&Path>,
    ) -> Option<FixedError> {
        let Some((passed, dir)) = passed.zip(resolved_root) else {
            return self.run(check, root, started);
        };
        let key = CheckKey::new(dir, check);
        if passed.seen.contains(&key) {
            return None;
        }
        let why = self.run(check, root, started);
        if why.is_none() {
            passed.seen.insert(key);
        }
        why
    }

    /// Runs one CHECK. Returns why it did not pass.
    fn run(&self, check: &CheckArgv, root: &Path, started: Instant) -> Option<FixedError> {
        let left = self.budget.saturating_sub(started.elapsed());
        if left <= LEAST_TIME {
            return Some(FixedError::new("the checks' time budget ran out"));
        }
        let limit = self.timeout.min(left);
        let args = check.args().iter().map(OsString::from);
        let call = Call::new(
            check.name(),
            args,
            check_env(check.name(), &self.env),
            limit,
        )
        .safe_lookup()
        .cwd(root);
        match self.runner.run(&call) {
            Ok(output) if output.success() => None,
            Ok(output) => Some(FixedError::counted("exit ", i64::from(output.code), "")),
            Err(error) if error.is_timeout() => {
                let seconds = i64::try_from(limit.as_millis().div_ceil(1000)).unwrap_or(i64::MAX);
                Some(FixedError::counted("timed out after ", seconds, "s"))
            }
            Err(error) if error.is_missing() => Some(
                FixedError::new(check.name())
                    .joined(&FixedError::new(" is not installed on the system PATH")),
            ),
            Err(_) => Some(FixedError::new("could not start")),
        }
    }

    /// Checks a body file with the claims file and the refuter's report beside it.
    ///
    /// # Errors
    ///
    /// Returns the lines that say why the post is refused.
    pub fn check_body_file(&self, body: &Path, title: &str, cwd: &Path) -> Result<(), Vec<String>> {
        self.check_body_file_inner(body, title, cwd, None)
    }

    /// Checks a body file like [`Self::check_body_file`], reusing passed CHECKs in `passed`.
    ///
    /// # Errors
    ///
    /// Returns the lines that say why the post is refused.
    pub fn check_body_file_with(
        &self,
        body: &Path,
        title: &str,
        cwd: &Path,
        passed: &mut PassedChecks,
    ) -> Result<(), Vec<String>> {
        self.check_body_file_inner(body, title, cwd, Some(passed))
    }

    fn check_body_file_inner(
        &self,
        body: &Path,
        title: &str,
        cwd: &Path,
        passed: Option<&mut PassedChecks>,
    ) -> Result<(), Vec<String>> {
        let body_path = resolve_lenient(&cwd.join(body));
        let claims_path = beside(&body_path, ".claims");
        let Some(body) = read_text(&body_path) else {
            return Err(vec!["can't read the body file".to_owned()]);
        };
        let Some(claims) = read_text(&claims_path) else {
            return Err(vec![
                "the claims file is missing: a post from a body file needs <body file>.claims beside it (`NO CLAIMS` \
                 when it has no checkable token)"
                    .to_owned(),
            ]);
        };
        let verdicts_path = beside(&body_path, ".refuter.md");
        let verdicts = read_text(&verdicts_path);
        let input = CheckInput {
            post: Post { title, body: &body },
            claims: &claims,
            verdicts: verdicts.as_deref(),
            files: &[&body_path, &claims_path, &verdicts_path],
        };
        let result = self.check_inner(input, &self.repo_root(cwd), passed);
        if result.is_ok() {
            Ok(())
        } else {
            Err(result.describe(8))
        }
    }

    /// Checks a title and a body from the command line, which can hold no fact that needs a claim.
    ///
    /// # Errors
    ///
    /// Returns the line that says why the post is refused.
    pub fn check_inline(&self, post: Post<'_>, cwd: &Path) -> Result<(), Vec<String>> {
        const MAX_FACTS: usize = 6;
        let names = self.place_names(&self.repo_root(cwd));
        let found = facts(
            &format!("{}\n{}", post.title, post.body),
            &FactKind::INLINE,
            &names,
        );
        if found.is_empty() {
            return Ok(());
        }
        let shown: Vec<String> = found
            .iter()
            .take(MAX_FACTS)
            .map(|fact| format!("{} `{}`", fact.kind, fact.shown()))
            .collect();
        let more = if found.len() > MAX_FACTS {
            " and more"
        } else {
            ""
        };
        Err(vec![format!(
            "the inline title or body holds checkable facts: {}{more}",
            shown.join(", ")
        )])
    }
}

/// Returns the facts of a post that no claim names. A claim covers a whole token only: `1.0.210` doesn't cover `1.0.21`.
fn uncovered(post: Post<'_>, claims: &[Claim], names: &BTreeSet<String>) -> Vec<Fact> {
    let mut covered = BTreeSet::new();
    for claim in claims {
        match &claim.statement {
            Statement::Proposed(token) => {
                covered.insert(token.clone());
            }
            _ => covered.extend(
                facts(&claim.source, &FactKind::FILE, names)
                    .into_iter()
                    .map(|fact| fact.text),
            ),
        }
    }
    covered.remove(UNREADABLE);
    facts(
        &format!("{}\n{}", post.title, post.body),
        &FactKind::FILE,
        names,
    )
    .into_iter()
    .filter(|fact| !covered.contains(&fact.text))
    .map(|fact| Fact {
        text: fact.shown(),
        kind: fact.kind,
    })
    .collect()
}

fn beside(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    PathBuf::from(name)
}

fn read_text(path: &Path) -> Option<String> {
    // A pipe or a device could block for ever.
    path.is_file().then_some(())?;
    std::fs::read_to_string(path).ok().map(unix_line_ends)
}
