//! The claims gate: checks the facts in an issue, pull request or comment before `gh` posts them.
//!
//! - A body file needs a claims file beside it that passes the check now. A saved pass counts for nothing.
//! - Text on the command line must hold no fact that needs a claim.
//! - A text that the gate can't read is refused, and so is a body that the same command can still change.
//!
//! `CLAIMS_GUARD=0` turns the gate off. A refusal names lines, kinds and tokens, and never a path or the text of a body.

use std::path::{Path, PathBuf};

use byte_stack_core::claims::{ClaimsChecker, PassedChecks, Post};
use byte_stack_core::fs_safe::{read_bounded, resolve_lenient};
use byte_stack_core::hook::{Event, HookOutput};
use byte_stack_core::shell::{
    Arg, ArgKind, GhApiCommand, GhPost, Input, ShellAnalysis, SimpleCommand, WriteTarget,
    gh_readings, parse_gh_api, parse_gh_post,
};
use serde_json::Value;

use crate::Context;
use crate::command::Command;
use crate::settings::text;

/// The most bytes that the gate reads of a file for `gh api`.
const MAX_REQUEST: u64 = 1 << 20;

/// Programs that write what their arguments say, in ways that the shell analysis has no list for.
const FETCHERS: [&str; 5] = ["curl", "wget", "patch", "tar", "unzip"];

/// The quotes around a GraphQL string that can span lines.
const BLOCK_QUOTE: &str = "\"\"\"";

const INTERPRETERS: [&str; 5] = ["python", "python3", "node", "ruby", "perl"];

/// The Git commands that change files.
const GIT_WRITES: [&str; 8] = [
    "apply", "checkout", "clean", "mv", "reset", "restore", "rm", "stash",
];

/// Parts of a REST endpoint that hold text for people.
const DISCUSSIONS: [&str; 4] = ["issues", "pulls", "comments", "reviews"];

const HOW_TO_POST: &str = "Run `sh \"<bmode directory>/bin/launch.sh\" byte-stack assets resolve references claims.md` to \
    find the claims rules. Write the body to <file> and put one claim per fact in <file>.claims. Run `sh \
    \"<bmode directory>/bin/launch.sh\" byte-stack check-claims <file>` until it passes, then post with \
    `--body-file <literal path>`, or with `-F body=@<literal path>` for `gh api`.";

const HIDDEN_QUERY: &str = "the GraphQL query is computed by the shell, so the hook can't read it";

/// Fixed refusal for `gh api` calls with a plain option after `api` that the parser doesn't know.
/// Shared by REST and GraphQL.
const UNKNOWN_API_OPTION: &str = "the hook doesn't know an option of this call, or how it is written. \
    If its name is misspelled, correct it. Otherwise leave the option out, even when `gh api --help` lists it, \
    because a newer `gh` can have options that the hook doesn't know. Give a switch its value \
    in the long form: `--include=true`, not `-i=true`.";

/// Fixed refusal for `gh api` calls with a word the shell can split or hide. Shared by REST and GraphQL.
const UNSURE_API: &str = "a part of the call is computed by the shell and can add a flag, so the hook can't read it. \
    Write each option out: a switch such as `--silent` without a value, and any other option with its value as a \
    separate word: `--header \"$VALUE\"`. Put double quotes around the endpoint, a header value or any other value \
    that holds a variable, a command substitution, `*`, `?`, `[` or `{a,b}`. Inside the quotes, use only `$NAME`, \
    `${NAME}` or `$(command)`. For any other expansion, such as `$1`, `${NAME:-x}`, `${NAME%.git}` or `$((N + 1))`, \
    set a plain variable first, and one more for each command substitution or `$((...))` inside it: \
    `D=$(git rev-parse HEAD); N=${SHA:-$D}; gh api \"repos/o/r/commits/$N\"`.";

/// Names the way out for a GraphQL call that the gate also checks as a REST post.
const ALSO_REST: &str = "the hook can't tell the endpoint, so it checks the call as a REST post too. For a GraphQL call, \
    write the endpoint as `graphql`, and name another server with `--hostname`";

/// Fixed refusal when too many ambiguous words before the `gh` subcommand exceed the reading limit.
const TOO_MANY_READINGS: &str = "too many computed words stand before the `gh` command, so the hook can't tell \
    which command runs. Put the `gh` subcommand first, before its options, and quote option values";

/// Added when the shell computes the program's name or its path, so an agent calling another program knows how to make
/// it pass.
const COMPUTED_PROGRAM: &str = "the shell computes the program's name or its path, so the hook reads the call as `gh`. \
    If the call runs another program, write its name or its whole path out to let the call pass.";

/// Why a post is refused, one line for each reason.
type Refused = Vec<String>;

/// A `gh` command that the gate refuses.
struct Refusal {
    label: &'static str,
    reasons: Refused,
    /// Whether the text ends with the steps for a claims file.
    with_guide: bool,
}

impl Refusal {
    fn text(&self) -> String {
        let text = format!(
            "Claims gate refused `gh {}`:\n- {}",
            self.label,
            self.reasons.join("\n- ")
        );
        if self.with_guide {
            format!("{text}\n{HOW_TO_POST}")
        } else {
            text
        }
    }
}

fn refused<T>(line: &str) -> Result<T, Refused> {
    Err(vec![line.to_owned()])
}

/// Checks each post that a shell command makes.
pub(crate) fn run(context: &Context<'_>, command: Option<&Command<'_>>) -> HookOutput {
    let Some(command) = command else {
        return HookOutput::default();
    };
    if context.input.event != Event::PreToolUse || text(context.env, "CLAIMS_GUARD") == "0" {
        return HookOutput::default();
    }
    match check(context, command) {
        Ok(()) => HookOutput::default(),
        Err(refusal) => HookOutput::denial(refusal.text()),
    }
}

fn check(context: &Context<'_>, command: &Command<'_>) -> Result<(), Refusal> {
    let unread = "a part of the command is computed by the shell or incomplete, so the hook can't read it. Run the post alone, as a \
         plain `gh` command";
    let refuse_unread = || {
        Err(Refusal {
            label: "post",
            reasons: vec![unread.to_owned()],
            with_guide: true,
        })
    };
    let Some(analysis) = command.analysis() else {
        return if mentions_post(command.text) {
            refuse_unread()
        } else {
            Ok(())
        };
    };
    let checker = ClaimsChecker::new(context.runner.clone(), context.env);
    let folder = context.cwd();
    for (at, one) in analysis.commands.iter().enumerate() {
        // A program that only the shell knows can be `gh` too.
        let is_computed_program = one
            .argv
            .first()
            .is_some_and(|program| program.known().is_none());
        if one.name() != Some("gh") && !is_computed_program {
            continue;
        }
        let gate = Gate {
            checker: &checker,
            folder: &folder,
            analysis,
            passed: PassedChecks::new(),
        };
        gate.command(at, one).map_err(|mut refusal| {
            if is_computed_program {
                refusal.reasons.push(COMPUTED_PROGRAM.to_owned());
            }
            refusal
        })?;
    }
    if !analysis.complete && mentions_post(command.text) {
        return refuse_unread();
    }
    Ok(())
}

/// Reports a text that may hold a post, for a command that the gate can't read.
fn mentions_post(text: &str) -> bool {
    let plain: String = text.chars().filter(|c| !"'\"\\".contains(*c)).collect();
    let words: Vec<&str> = plain
        .split(|c: char| !c.is_ascii_alphanumeric() && !"-_".contains(c))
        .collect();
    let Some(at) = words.iter().position(|word| *word == "gh") else {
        return false;
    };
    let has = |wanted: &[&str]| words[at..].iter().any(|word| wanted.contains(word));
    let is_post = has(&["issue", "pr"]) && has(&["create", "new", "comment", "edit", "review"]);
    let is_flag = |word: &&str| {
        [
            "-f",
            "-F",
            "-X",
            "--field",
            "--raw-field",
            "--input",
            "--method",
        ]
        .iter()
        .any(|flag| word.starts_with(flag))
    };
    is_post || (has(&["api"]) && words[at..].iter().any(is_flag))
}

struct Gate<'a> {
    checker: &'a ClaimsChecker,
    /// The session's folder, for a command whose own folder is unknown.
    folder: &'a Path,
    analysis: &'a ShellAnalysis,
    /// Passed CHECKs remembered across readings of one command, dropped before the next.
    passed: PassedChecks,
}

impl<'a> Gate<'a> {
    /// Checks every reading of one `gh` (or computed-program) command.
    fn command(mut self, at: usize, one: &SimpleCommand) -> Result<(), Refusal> {
        let readings = gh_readings(one.args());
        // Two readings often give the same post, or differ only in a field such as `--title`.
        // Skip repeated parsed posts here; `self.passed` reuses passed CHECKs across readings.
        let (mut posts, mut calls) = (Vec::new(), Vec::new());
        for args in readings.iter() {
            if let Some(post) = parse_gh_post(args).filter(GhPost::posts) {
                if posts.contains(&post) {
                    continue;
                }
                self.post(at, one, &post).map_err(|reasons| Refusal {
                    label: post.command,
                    reasons,
                    with_guide: true,
                })?;
                posts.push(post);
            } else if let Some(call) = parse_gh_api(args).filter(GhApiCommand::is_write) {
                if calls.contains(&call) {
                    continue;
                }
                // `api` refuses an unknown option first and any other unsure call next, each with its own fixed text.
                let with_guide = !call.unknown_option && (!call.unsure || call.shows_write());
                self.api(at, one, &call).map_err(|reasons| Refusal {
                    label: "api",
                    reasons,
                    with_guide,
                })?;
                calls.push(call);
            }
        }
        if readings.is_too_many() {
            return Err(Refusal {
                label: "post",
                reasons: vec![TOO_MANY_READINGS.to_owned()],
                with_guide: false,
            });
        }
        Ok(())
    }

    /// Checks one `gh issue` or `gh pr` post.
    fn post(&mut self, at: usize, command: &SimpleCommand, post: &GhPost) -> Result<(), Refused> {
        if post.unsure {
            return refused(
                "a word of the call is computed by the shell and can add a title, a body or a flag, so the hook can't read \
                 it. Write each option out, and put a variable that names the issue or pull request in double quotes",
            );
        }
        let title = match &post.title {
            None => "",
            Some(title) => title.known().map_or_else(
                || {
                    refused(
                        "The title is computed. --title requires literal text. The hook can't read a shell variable or \
                         command substitution.",
                    )
                },
                Ok,
            )?,
        };
        if let Some(file) = &post.body_file {
            let Some(path) = file.known() else {
                return refused(
                    "--body-file requires a literal path. The hook can't read a shell variable or command substitution.",
                );
            };
            if path == "-" {
                return self.inline(command, title, input_text(command)?);
            }
            return self.file(at, command, path, title);
        }
        if let Some(body) = &post.body {
            return match (&body.kind, body.known()) {
                (ArgKind::File(path), _) => self.file(at, command, path, title),
                (_, Some(text)) => self.inline(command, title, text),
                _ => refused("the body is computed by the shell, so the hook can't read it"),
            };
        }
        // A comment needs a text, so a word that the shell fills in must hold it.
        if post.computed_target.is_some() && post.command.ends_with("comment") {
            return refused("the body is computed by the shell, so the hook can't read it");
        }
        self.inline(command, title, "")
    }

    /// Checks one `gh api` call that can change something.
    fn api(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        call: &GhApiCommand,
    ) -> Result<(), Refused> {
        if call.unknown_option {
            return refused(UNKNOWN_API_OPTION);
        }
        if call.unsure {
            return refused(UNSURE_API);
        }
        let endpoint = call.endpoint.as_ref();
        let path = endpoint.map_or("", |endpoint| endpoint.text.as_str());
        let mut parts = path
            .split(['?', '#'])
            .next()
            .unwrap_or_default()
            .split('/')
            .filter(|part| !part.is_empty());
        let is_known = endpoint.is_some_and(|endpoint| endpoint.known().is_some());
        let is_graphql = parts
            .clone()
            .next_back()
            .is_some_and(|part| part.eq_ignore_ascii_case("graphql"));
        let has_query = || {
            call.fields
                .iter()
                .any(|field| field.text.starts_with("query="))
        };
        if !is_known && has_query() {
            // A computed or missing endpoint can be GraphQL or a REST path, even when it ends in `/graphql`. `graphql`
            // reads the input file, so only the fields are left.
            self.graphql(at, command, call)?;
            return self.fields(at, command, call).map_err(|mut reasons| {
                reasons.push(ALSO_REST.to_owned());
                reasons
            });
        }
        if is_graphql {
            return self.graphql(at, command, call);
        }
        if is_known && !parts.any(|part| DISCUSSIONS.contains(&part)) {
            return Ok(());
        }
        self.rest(at, command, call)
    }

    /// Checks a REST call's input file and text fields.
    fn rest(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        call: &GhApiCommand,
    ) -> Result<(), Refused> {
        if let Some(input) = &call.input {
            self.request(at, command, input)?;
        }
        self.fields(at, command, call)
    }

    /// Checks the title and body fields of a REST call.
    fn fields(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        call: &GhApiCommand,
    ) -> Result<(), Refused> {
        let mut title = "";
        let mut bodies = Vec::new();
        for field in &call.fields {
            let (name, value) = field.text.split_once('=').unwrap_or((&field.text, ""));
            if is_plain(name) && !is_text_field(name) {
                continue;
            }
            if field.known().is_none() {
                return refused(
                    "a title or body field is computed by the shell, so the hook can't read it",
                );
            }
            if name == "title" && !value.starts_with('@') {
                title = value;
            } else {
                bodies.push(value);
            }
        }
        if bodies.is_empty() {
            return self.inline(command, title, "");
        }
        bodies
            .iter()
            .try_for_each(|body| self.field(at, command, title, body))
    }

    /// Checks a field's value. `@<path>` stands for a file, and `@-` for the standard input.
    fn field(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        title: &str,
        value: &str,
    ) -> Result<(), Refused> {
        match value.strip_prefix('@') {
            Some("-") => self.inline(command, title, input_text(command)?),
            Some(path) => {
                let file = locate(command, path)?;
                if file.exists() {
                    self.file(at, command, path, title)
                } else {
                    // `--raw-field` posts the text itself, such as a mention. Nothing may create the file first.
                    self.unchanged(at, &file)?;
                    self.inline(command, title, value)
                }
            }
            None => self.inline(command, title, value),
        }
    }

    /// Checks a GraphQL call that is not known to be a query.
    fn graphql(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        call: &GhApiCommand,
    ) -> Result<(), Refused> {
        if let Some(input) = &call.input {
            return self.request(at, command, input);
        }
        // gh sends one of several queries, and which one depends on its version and on `-f` or `-F`. So each one counts.
        let mut queries = Vec::new();
        let mut texts = Vec::new();
        let mut has_hidden = false;
        let mut has_text = false;
        for field in &call.fields {
            let (name, value) = field.text.split_once('=').unwrap_or((&field.text, ""));
            has_text |= is_text_field(name);
            match (name, field.known(), value.strip_prefix('@')) {
                (_, None, _) if name == "query" || !is_plain(name) => {
                    return refused(HIDDEN_QUERY);
                }
                (_, None, _) => has_hidden |= !is_id(field),
                ("query", _, Some("-")) => queries.push(input_text(command)?.to_owned()),
                ("query", _, Some(path)) => {
                    let file = locate(command, path)?;
                    self.unchanged(at, &file)?;
                    queries.push(read_request(&file)?);
                }
                ("query", ..) => queries.push(value.to_owned()),
                _ => texts.push(value),
            }
        }
        if queries.is_empty() {
            return refused(HIDDEN_QUERY);
        }
        let posts_text =
            |query: &String| changes_text(query) || (has_text && query.contains("mutation"));
        if !queries.iter().any(posts_text) {
            return Ok(());
        }
        if has_hidden {
            return refused("a GraphQL field is computed by the shell, so the hook can't read it");
        }
        self.inline(command, "", &queries.join("\n"))?;
        texts
            .iter()
            .try_for_each(|value| self.field(at, command, "", value))
    }

    /// Checks the JSON that `--input` sends. Its text needs a claims file as soon as it holds a fact.
    fn request(&mut self, at: usize, command: &SimpleCommand, input: &Arg) -> Result<(), Refused> {
        let Some(path) = input.known() else {
            return refused(
                "--input requires a literal path. The hook can't read a shell variable or command substitution.",
            );
        };
        let file = if path == "-" {
            None
        } else {
            Some(locate(command, path)?)
        };
        let body = match &file {
            None => input_text(command)?.to_owned(),
            Some(file) => {
                self.unchanged(at, file)?;
                read_request(file)?
            }
        };
        let Ok(request) = serde_json::from_str::<Value>(&body) else {
            return refused("the --input body is not JSON");
        };
        let mut texts = Vec::new();
        collect_texts(&request, false, &mut texts);
        let cwd = self.cwd(command);
        let result = self.inline(command, "", &texts.join("\n"));
        match (result, file) {
            (Err(_), Some(file)) => {
                self.checker
                    .check_body_file_with(&file, "", cwd, &mut self.passed)
            }
            (result, _) => result,
        }
    }

    fn cwd<'c>(&self, command: &'c SimpleCommand) -> &'c Path
    where
        'a: 'c,
    {
        command.cwd.as_deref().unwrap_or(self.folder)
    }

    fn inline(&self, command: &SimpleCommand, title: &str, body: &str) -> Result<(), Refused> {
        self.checker
            .check_inline(Post { title, body }, self.cwd(command))
    }

    fn file(
        &mut self,
        at: usize,
        command: &SimpleCommand,
        path: &str,
        title: &str,
    ) -> Result<(), Refused> {
        let file = locate(command, path)?;
        self.unchanged(at, &file)?;
        let cwd = self.cwd(command);
        self.checker
            .check_body_file_with(&file, title, cwd, &mut self.passed)
    }

    /// Refuses a file that the same command can change between this check and the post.
    fn unchanged(&self, post: usize, file: &Path) -> Result<(), Refused> {
        let kept = ["", ".claims", ".refuter.md"].map(|end| {
            let mut name = file.as_os_str().to_owned();
            name.push(end);
            PathBuf::from(name)
        });
        let is_changed = self
            .analysis
            .commands
            .iter()
            .enumerate()
            .any(|(at, command)| {
                (at <= post || self.analysis.may_overlap(post, at))
                    && kept.iter().any(|kept| may_change(command, kept))
            });
        if is_changed {
            return refused(
                "the same command can still change the body, its claims or its refuter report after this check. Write the \
                 files in an earlier command, and post in a command of its own",
            );
        }
        Ok(())
    }
}

/// Returns the text that a command reads, when the command line shows it.
fn input_text(command: &SimpleCommand) -> Result<&str, Refused> {
    match &command.input {
        Input::Text(text) => Ok(text),
        Input::Inherited | Input::Unknown => {
            refused("the body comes from standard input the hook can't read")
        }
    }
}

/// Returns a file from the root.
fn locate(command: &SimpleCommand, path: &str) -> Result<PathBuf, Refused> {
    let path = Path::new(path);
    match &command.cwd {
        _ if path.is_absolute() => Ok(resolve_lenient(path)),
        Some(cwd) => Ok(resolve_lenient(&cwd.join(path))),
        None => refused(
            "the body file has a relative path, and the hook can't tell the folder. Use a literal path from the root",
        ),
    }
}

fn read_request(file: &Path) -> Result<String, Refused> {
    match read_bounded(file, MAX_REQUEST) {
        Ok((bytes, false)) => String::from_utf8(bytes).ok(),
        _ => None,
    }
    .map_or_else(|| refused("can't read the request file"), Ok)
}

/// Reports a command that may write, move or remove `kept`.
fn may_change(command: &SimpleCommand, kept: &Path) -> bool {
    let name = command.name().unwrap_or_default();
    let args = command.args();
    let is_recursive = args.iter().any(|arg| {
        arg.text == "--recursive"
            || arg.text == "--archive"
            || (arg.text.starts_with('-')
                && !arg.text.starts_with("--")
                && arg.text.contains(['r', 'R', 'a']))
    });
    let takes_folders =
        ["mv", "rm", "ln", "rsync"].contains(&name) || (name == "cp" && is_recursive);
    let is_hit = |write: &WriteTarget| match &write.path {
        None => true,
        Some(path) => {
            path == kept
                || (takes_folders && kept.starts_with(path))
                || glob_parent(path).is_some_and(|folder| kept.starts_with(folder))
        }
    };
    if command.writes.iter().any(is_hit) {
        return true;
    }
    // The analysis finds no path with a space in an inline script.
    let is_in_script =
        |text: &str| text.contains('(') && kept.to_str().is_some_and(|kept| text.contains(kept));
    if INTERPRETERS.contains(&name)
        && (args.iter().any(|arg| is_in_script(&arg.text))
            || matches!(&command.input, Input::Text(text) if is_in_script(text)))
    {
        return true;
    }
    let is_writer = FETCHERS.contains(&name)
        || (name == "git"
            && args
                .iter()
                .any(|arg| GIT_WRITES.contains(&arg.text.as_str())));
    let names_kept = |arg: &Arg| {
        // An option can hold the path too, as in `--output=<path>` or `-o<path>`.
        let path = arg.text.rsplit('=').next().unwrap_or_default();
        kept.to_str().is_some_and(|kept| arg.text.ends_with(kept))
            || command
                .cwd
                .as_ref()
                .is_some_and(|cwd| resolve_lenient(&cwd.join(path)) == kept)
    };
    is_writer && args.iter().any(names_kept)
}

/// Returns the folder above the first part of a path that is a pattern.
fn glob_parent(path: &Path) -> Option<PathBuf> {
    let is_pattern = |part: &std::ffi::OsStr| part.to_string_lossy().contains(['*', '?', '[', '{']);
    path.iter()
        .any(is_pattern)
        .then(|| path.iter().take_while(|part| !is_pattern(part)).collect())
}

/// Reports a field's name in which the shell computes nothing.
fn is_plain(name: &str) -> bool {
    name.chars()
        .all(|c| c.is_ascii_alphanumeric() || "_-[]".contains(c))
}

/// Reports a field such as `body`, `title` or `comments[][body]`.
fn is_text_field(name: &str) -> bool {
    let last = name.rsplit('[').next().unwrap_or_default();
    ["title", "body"].contains(&last.trim_end_matches(']'))
}

/// Reports a computed field that can hold no prose by its name, such as `threadId` or `owner`. Without quotes, its value
/// can add more fields.
fn is_id(field: &Arg) -> bool {
    let name = field.text.split_once('=').map_or("", |(name, _)| name);
    let is_plain = name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
    let is_reference = ["id", "Id", "ID", "oid", "Oid", "number"]
        .iter()
        .any(|end| name.ends_with(end));
    !field.splits && is_plain && (is_reference || ["owner", "repo", "name"].contains(&name))
}

/// Reports a GraphQL document that can write text for people. Resolving a review thread writes none.
fn changes_text(query: &str) -> bool {
    let query = query.to_lowercase();
    // GraphQL ignores comments, white space and commas.
    let compact: String = without_comments(&query)
        .chars()
        .filter(|c| !c.is_whitespace() && *c != ',')
        .collect();
    // A variable for the whole input can carry any field.
    query.contains("mutation")
        && (["body", "title", "comment", "$input"]
            .iter()
            .any(|word| query.contains(word))
            || compact.contains("input:$"))
}

/// Removes the comments of a GraphQL document. A `#` inside a string starts none.
fn without_comments(document: &str) -> String {
    let mut kept = String::with_capacity(document.len());
    let mut rest = document;
    while let Some(at) = rest.find(['"', '#']) {
        let (before, found) = rest.split_at(at);
        kept.push_str(before);
        if found.starts_with('#') {
            rest = found.find(['\n', '\r']).map_or("", |end| &found[end..]);
        } else {
            let (string, after) = found.split_at(string_len(found));
            kept.push_str(string);
            rest = after;
        }
    }
    kept.push_str(rest);
    kept
}

/// Returns the length of the GraphQL string at the start of a text, with its quotes. An open string takes the whole text.
fn string_len(text: &str) -> usize {
    let quote = if text.starts_with(BLOCK_QUOTE) {
        BLOCK_QUOTE
    } else {
        "\""
    };
    let mut at = quote.len();
    while let Some(next) = text[at..].find(['"', '\\']) {
        at += next;
        if text[at..].starts_with(quote) {
            return at + quote.len();
        }
        let is_escape = text[at..].starts_with('\\');
        at += 1;
        // A block string has one escape, `\"""`. A plain string can escape any character.
        if is_escape && quote == BLOCK_QUOTE {
            at += if text[at..].starts_with(quote) {
                quote.len()
            } else {
                0
            };
        } else if is_escape {
            at += text[at..].chars().next().map_or(0, char::len_utf8);
        }
    }
    text.len()
}

/// Collects the texts that a request posts: each title and body, and everything that goes with a GraphQL query.
fn collect_texts<'a>(value: &'a Value, is_text: bool, texts: &mut Vec<&'a str>) {
    match value {
        Value::String(text) if is_text => texts.push(text),
        Value::Array(items) => items
            .iter()
            .for_each(|item| collect_texts(item, is_text, texts)),
        Value::Object(fields) => {
            for (name, value) in fields {
                let is_text =
                    is_text || ["title", "body", "query", "variables"].contains(&name.as_str());
                collect_texts(value, is_text, texts);
            }
        }
        _ => {}
    }
}
