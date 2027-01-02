//! Reads what a `gh` call would post.

use super::analyze::{Arg, ArgKind};

/// The most command-first readings that [`gh_readings`] collects for one `gh` call.
///
/// Only plain words that can be a command word for [`parse_gh_post`] or [`parse_gh_api`] count
/// toward this limit (`api`, a group in [`POSTS`], or a verb of that group). Normal calls produce
/// 0 or 1 reordered reading. A limit of 32 leaves room for calls with several computed words
/// before the command (up to 5 repeated `$A issue $B comment` groups, giving 25 readings, or 32
/// `$X api` pairs) and keeps worst-case work small. Calls past this limit set
/// [`GhReadings::is_too_many`] so hooks refuse them instead of hanging or letting them pass
/// unread.
pub const MAX_GH_READINGS: usize = 32;

/// The readings of the arguments after `gh`.
///
/// The original argument slice always comes first so callers preserve every existing refusal and
/// its reason before checking any reordered command-first reading. Command-first calls borrow the
/// input slice without allocating.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct GhReadings<'a> {
    original: &'a [Arg],
    reordered: Vec<Vec<Arg>>,
    too_many: bool,
}

impl<'a> GhReadings<'a> {
    const fn one(original: &'a [Arg]) -> Self {
        Self {
            original,
            reordered: Vec::new(),
            too_many: false,
        }
    }

    const fn too_many(original: &'a [Arg]) -> Self {
        Self {
            original,
            reordered: Vec::new(),
            too_many: true,
        }
    }

    /// Reports whether the call exceeded [`MAX_GH_READINGS`].
    #[must_use]
    pub const fn is_too_many(&self) -> bool {
        self.too_many
    }

    /// Iterates over the readings in order, with the original slice first.
    ///
    /// When [`Self::is_too_many`] is `true`, this yields only the original slice so callers can
    /// preserve its refusal reason before reporting the limit.
    pub fn iter(&self) -> impl Iterator<Item = &[Arg]> {
        std::iter::once(self.original).chain(self.reordered.iter().map(Vec::as_slice))
    }
}

/// Turns the arguments after `gh` into the readings to check: today's slice first, then each
/// command-first reading that `gh` (Cobra `stripFlags`) can find for a command that
/// [`parse_gh_post`] or [`parse_gh_api`] reads.
///
/// Each reordered reading puts the command words (`api`, or `<group> <verb>`) first, followed by
/// every other word in its original order. Command-first calls borrow the input slice with no
/// allocation.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::{Arg, gh_readings, parse_gh_post};
///
/// let args = ["--body", "Done.", "issue", "comment", "1"].map(Arg::literal);
/// let readings = gh_readings(&args);
/// assert!(!readings.is_too_many());
/// let post = readings
///     .iter()
///     .find_map(parse_gh_post)
///     .expect("found behind leading option");
/// assert_eq!(post.command, "issue comment");
/// assert_eq!(post.body, Some(Arg::literal("Done.")));
/// ```
#[must_use]
pub fn gh_readings(args: &[Arg]) -> GhReadings<'_> {
    let [first, rest @ ..] = args else {
        return GhReadings::one(args);
    };
    if is_plain_word(first) {
        let is_group = first
            .known()
            .is_some_and(|word| POSTS.iter().any(|(group, _, _)| *group == word));
        if !is_group || rest.first().is_none_or(is_plain_word) {
            return GhReadings::one(args);
        }
    }
    let Some(firsts) = next_command_words(args, None, MAX_GH_READINGS) else {
        return GhReadings::too_many(args);
    };
    let mut reordered: Vec<Vec<Arg>> = Vec::new();
    for i1 in firsts {
        if args[i1].known() == Some("api") {
            if reordered.len() >= MAX_GH_READINGS {
                return GhReadings::too_many(args);
            }
            reordered.push(move_to_front(args, &[i1]));
            continue;
        }
        let remaining = MAX_GH_READINGS.saturating_sub(reordered.len());
        let Some(seconds) = next_command_words(args, Some(i1), remaining) else {
            return GhReadings::too_many(args);
        };
        for i2 in seconds {
            reordered.push(move_to_front(args, &[i1, i2]));
        }
    }
    GhReadings {
        original: args,
        reordered,
        too_many: false,
    }
}

/// Reports a literal, non-empty word that does not start with `-`.
fn is_plain_word(arg: &Arg) -> bool {
    !arg.splits
        && arg
            .known()
            .is_some_and(|text| !text.is_empty() && !text.starts_with('-'))
}

/// Reports whether a literal option in front of the command takes the next word in `gh`.
///
/// Matches Cobra's `stripFlags` on `gh`: `--name` or a single-letter `-x` with no value attached
/// takes the next word, except `--help` (never) and `--version` (not before the first word).
fn option_takes_next(text: &str, is_first: bool) -> bool {
    if text.contains('=') {
        return false;
    }
    if text.starts_with("--") {
        text != "--help" && !(text == "--version" && is_first)
    } else {
        text.len() == 2
    }
}

/// Reports a non-splitting `--name=<computed>` word whose option name is literal.
///
/// Such a word always keeps its `=` after shell expansion, so `gh` never lets it take the next word.
fn is_named_long_option(arg: &Arg) -> bool {
    !arg.splits
        && arg.text.starts_with("--")
        && arg
            .text
            .split_once('=')
            .is_some_and(|(name, _)| name.len() > 2 && !name.contains(['$', '`']))
}

/// Returns every index in `args` (excluding `group`) that `gh` can take as the next command word
/// of a call read by [`parse_gh_post`] or [`parse_gh_api`], stopping early and returning `None`
/// if more than `limit` positions are reachable.
fn next_command_words(args: &[Arg], group: Option<usize>, limit: usize) -> Option<Vec<usize>> {
    let len = args.len() - usize::from(group.is_some());
    let index_at = |offset: usize| match group {
        Some(at) if offset >= at => offset + 1,
        _ => offset,
    };
    let group_text = group.and_then(|at| args[at].known());
    let is_first = group.is_none();
    let mut reachable = vec![false; len + 1];
    // After the group, `gh` reads its words again from the start, where `--version` takes the next word. Start behind the
    // group too, so that a call with `--version` in front gets the answer of its command-first form.
    reachable[0] = true;
    reachable[group.unwrap_or(0)] = true;
    let mut found = Vec::new();
    for offset in 0..len {
        if !reachable[offset] {
            continue;
        }
        let at = index_at(offset);
        let arg = &args[at];
        let mark = |reachable: &mut [bool], step: usize| {
            if let Some(slot) = reachable.get_mut(offset + step) {
                *slot = true;
            }
        };
        if !arg.splits
            && let Some(text) = arg.known()
        {
            if text.is_empty() {
                mark(&mut reachable, 1);
            } else if text == "--" {
                // `--` ends option scanning; nothing after it is a command word.
            } else if text.starts_with('-') {
                let takes = option_takes_next(text, is_first);
                if takes && offset + 1 < len && args[index_at(offset + 1)].splits {
                    // The value can vanish or split into flags, so let it branch at the next word.
                    mark(&mut reachable, 1);
                } else {
                    mark(&mut reachable, 1 + usize::from(takes));
                }
            } else if is_parsed_command(group_text, text) {
                found.push(at);
                if found.len() > limit {
                    return None;
                }
            }
        } else if is_named_long_option(arg) {
            mark(&mut reachable, 1);
        } else {
            // A computed word (including `-R"$R"` or unquoted `$X`) can take 0 or 1 following word.
            mark(&mut reachable, 1);
            mark(&mut reachable, 2);
        }
    }
    Some(found)
}

/// Reports whether `word` can be a command word that [`parse_gh_post`] or [`parse_gh_api`] reads:
/// `api` or a group in [`POSTS`] when `group` is `None`, or a verb of `group` in [`POSTS`].
fn is_parsed_command(group: Option<&str>, word: &str) -> bool {
    match group {
        None => word == "api" || POSTS.iter().any(|(name, _, _)| *name == word),
        Some(group) => POSTS
            .iter()
            .any(|(name, verb, _)| *name == group && *verb == word),
    }
}

/// Builds one command-first reading: the words at `command`, then every other word in its old order.
fn move_to_front(args: &[Arg], command: &[usize]) -> Vec<Arg> {
    let mut out = Vec::with_capacity(args.len());
    for &at in command {
        out.push(args[at].clone());
    }
    for (at, arg) in args.iter().enumerate() {
        if !command.contains(&at) {
            out.push(arg.clone());
        }
    }
    out
}

/// A `gh` call that writes text to an issue or a pull request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct GhPost {
    /// The command after `gh`, such as `pr create`. An alias has its full name here.
    pub command: &'static str,
    /// The `--title` value.
    pub title: Option<Arg>,
    /// The `--body` value.
    pub body: Option<Arg>,
    /// The `--body-file` value.
    pub body_file: Option<Arg>,
    /// The `--base` value of `gh pr create` or `gh pr edit`.
    pub base: Option<Arg>,
    /// The `--repo` value, also when it comes before the command, as in `gh pr --repo o/r create`.
    pub repo: Option<Arg>,
    /// The `--head` value of `gh pr create`.
    pub head: Option<Arg>,
    /// Whether `--help` or `-h` makes the call print its help only. An unknown flag clears it, as for `dry_run`.
    pub help: bool,
    /// Whether `gh pr create --dry-run` only prints the post. An unknown flag clears it, because the flag can take
    /// `--dry-run` as its value.
    pub dry_run: bool,
    /// The issue or pull request, when only the shell knows it and it is one quoted word, such as `"$PR"`.
    pub computed_target: Option<Arg>,
    /// Whether another word can't be read, so that the call may hold another title, body or flag.
    pub unsure: bool,
}

impl GhPost {
    /// Reports whether the call can post. A `--dry-run` or a `--help` counts only when every word is read.
    #[must_use]
    pub const fn posts(&self) -> bool {
        !(self.dry_run || self.help) || self.unsure
    }
}

const POSTS: [(&str, &str, &str); 9] = [
    ("issue", "create", "issue create"),
    ("issue", "new", "issue create"),
    ("issue", "comment", "issue comment"),
    ("issue", "edit", "issue edit"),
    ("pr", "create", "pr create"),
    ("pr", "new", "pr create"),
    ("pr", "comment", "pr comment"),
    ("pr", "edit", "pr edit"),
    ("pr", "review", "pr review"),
];
/// The names of [`Field::Repo`], which can also come before the command.
const REPO: [&str; 2] = ["-R", "--repo"];
/// The options of `create` that take the next word, other than those in [`FIELDS`].
const CREATE_VALUES: [&str; 13] = [
    "-a",
    "--assignee",
    "-l",
    "--label",
    "-m",
    "--milestone",
    "-p",
    "--project",
    "--recover",
    "-r",
    "--reviewer",
    "-T",
    "--template",
];
/// The options of `edit` that take the next word, other than those in [`FIELDS`].
const EDIT_VALUES: [&str; 10] = [
    "--add-assignee",
    "--add-label",
    "--add-project",
    "--add-reviewer",
    "-m",
    "--milestone",
    "--remove-assignee",
    "--remove-label",
    "--remove-project",
    "--remove-reviewer",
];
/// The short `gh pr create` flags without a value: `--draft`, `--fill`, `--help`, `--web`.
const SWITCHES: &str = "dfhw";

#[derive(Clone, Copy)]
enum Field {
    Title,
    Body,
    BodyFile,
    Base,
    Repo,
    Head,
}

const FIELDS: [(&str, char, Field); 6] = [
    ("--title", 't', Field::Title),
    ("--body", 'b', Field::Body),
    ("--body-file", 'F', Field::BodyFile),
    ("--base", 'B', Field::Base),
    ("--repo", 'R', Field::Repo),
    ("--head", 'H', Field::Head),
];

fn short_field(letter: char) -> Option<Field> {
    FIELDS
        .iter()
        .find(|(_, short, _)| *short == letter)
        .map(|&(_, _, field)| field)
}

/// Reads the value of a flag that is on or off. The flag alone means on.
fn is_on(value: &str) -> bool {
    matches!(value, "" | "=true" | "=1" | "=t" | "=T" | "=TRUE" | "=True")
}

/// Reads the arguments after `gh`. Returns `None` when the call is no post.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::{Arg, parse_gh_post};
///
/// let args = ["pr", "comment", "7", "-b", "Done."].map(Arg::literal);
/// let post = parse_gh_post(&args).expect("a comment is a post");
/// assert_eq!(post.command, "pr comment");
/// assert_eq!(post.body, Some(Arg::literal("Done.")));
/// ```
#[must_use]
pub fn parse_gh_post(args: &[Arg]) -> Option<GhPost> {
    let head = command_words(args);
    let &(_, _, command) = POSTS
        .iter()
        .find(|&&(group, verb, _)| head.command == [group, verb])?;
    let mut post = GhPost {
        command,
        title: None,
        body: None,
        body_file: None,
        base: None,
        repo: head.repo,
        head: None,
        help: head.help,
        dry_run: false,
        computed_target: None,
        unsure: head.unsure,
    };
    let creates = command == "pr create";
    let mut targets: Vec<&Arg> = Vec::new();
    let mut has_unknown = head.has_unknown;
    let mut words = head.rest.into_iter();
    while let Some(word) = words.next() {
        let text = word.text.as_str();
        let is_flag = text.starts_with('-') && text != "-";
        // In `--title="$TITLE"`, only the value is computed.
        let is_named = || {
            let name = text.split_once('=').map(|(name, _)| name);
            text.starts_with("--") && name.is_some_and(|name| !name.contains(['$', '`']))
        };
        if word.splits || (is_flag && word.kind != ArgKind::Literal && !is_named()) {
            // `$FLAGS` or `$(...)` can hold any flag.
            post.unsure = true;
            continue;
        }
        if !is_flag {
            targets.push(word);
            continue;
        }
        if text == "--" {
            break;
        }
        if let Some(value) = text.strip_prefix("--dry-run") {
            // The last one wins, as in gh.
            post.dry_run = creates && is_on(value);
        } else if let Some(value) = text.strip_prefix("--help") {
            post.help = is_on(value);
        } else if text.starts_with("--") {
            let (name, attached) = match text.split_once('=') {
                Some((name, value)) => (name, Some(word.after(text.len() - value.len()))),
                None => (text, None),
            };
            if let Some(&(_, _, field)) = FIELDS.iter().find(|(long, _, _)| *long == name) {
                let value = attached.or_else(|| words.next().cloned());
                post.set(field, value);
            } else if attached.is_none() && takes_value(command, name) {
                post.skip(words.next());
            }
        } else {
            has_unknown |= !post.short_flags(word, creates, &mut words);
        }
    }
    post.dry_run &= !has_unknown;
    post.help &= !has_unknown;
    if let Some(target) = targets.iter().find(|word| word.kind != ArgKind::Literal) {
        // One quoted word names what the call is about. A new post has no such word, and a second one can be a flag.
        if targets.len() == 1 && !command.ends_with("create") {
            post.computed_target = Some((*target).clone());
        } else {
            post.unsure = true;
        }
    }
    Some(post)
}

impl GhPost {
    fn set(&mut self, field: Field, value: Option<Arg>) {
        let Some(value) = value else { return };
        self.unsure |= value.splits;
        *match field {
            Field::Title => &mut self.title,
            Field::Body => &mut self.body,
            Field::BodyFile => &mut self.body_file,
            Field::Base => &mut self.base,
            Field::Repo => &mut self.repo,
            Field::Head => &mut self.head,
        } = Some(value);
    }

    /// Passes over the value of an option that holds no text. Without quotes, the value can add more flags.
    fn skip(&mut self, value: Option<&Arg>) {
        self.unsure |= value.is_some_and(|value| value.splits);
    }

    /// Reads one word of short flags, such as `-dt`. The first flag with a value takes the rest or the next word.
    /// Returns false for an unknown flag of `gh pr create`, and for a switch with a value, such as `-h=false`.
    fn short_flags<'a>(
        &mut self,
        word: &Arg,
        creates: bool,
        words: &mut impl Iterator<Item = &'a Arg>,
    ) -> bool {
        for (at, letter) in word.text.char_indices().skip(1) {
            let field = short_field(letter);
            if field.is_some() || takes_value(self.command, &format!("-{letter}")) {
                let end = at + letter.len_utf8();
                let value = if end < word.text.len() {
                    // `-t=x` and `-tx` mean the same.
                    let end = end + usize::from(word.text[end..].starts_with('='));
                    Some(word.after(end))
                } else {
                    words.next().cloned()
                };
                match field {
                    Some(field) => self.set(field, value),
                    None => self.skip(value.as_ref()),
                }
                return true;
            }
            if letter == '=' || (creates && !SWITCHES.contains(letter)) {
                return false;
            }
            self.help |= letter == 'h';
        }
        true
    }
}

/// Reports an option that takes the next word, other than those in [`FIELDS`].
fn takes_value(command: &str, option: &str) -> bool {
    let own: &[&str] = match command {
        "issue create" | "pr create" => &CREATE_VALUES,
        "issue edit" | "pr edit" => &EDIT_VALUES,
        _ => &[],
    };
    own.contains(&option)
}

struct CommandHead<'a> {
    command: Vec<&'a str>,
    repo: Option<Arg>,
    rest: Vec<&'a Arg>,
    help: bool,
    unsure: bool,
    has_unknown: bool,
}

/// Splits the first two plain words, and any `--repo` or `--help` flags before the second one, from the rest.
fn command_words(args: &[Arg]) -> CommandHead<'_> {
    let mut command = Vec::new();
    let mut repo = None;
    let mut help = false;
    let mut unsure = false;
    let mut has_unknown = false;
    let mut words = args.iter();
    while command.len() < 2
        && let Some(word) = words.next()
    {
        unsure |= word.splits;
        if word.text == "--" {
            break;
        }
        if REPO.contains(&word.text.as_str()) {
            repo = words.next().cloned();
            unsure |= repo.as_ref().is_some_and(|value| value.splits);
        } else if let Some(value) = attached_repo(&word.text) {
            repo = Some(word.after(word.text.len() - value.len()));
        } else if word.text.starts_with('-') && word.text != "-" {
            if word.kind != ArgKind::Literal {
                unsure = true;
            } else if let Some(value) = word.text.strip_prefix("--help") {
                help = is_on(value);
            } else if word.text == "-h" {
                help = true;
            } else {
                has_unknown = true;
            }
        } else {
            command.push(word.known().unwrap_or_default());
        }
    }
    CommandHead {
        command,
        repo,
        rest: words.collect(),
        help,
        unsure,
        has_unknown,
    }
}

/// Returns the value in `--repo=o/r`, `-R=o/r` or `-Ro/r`.
fn attached_repo(text: &str) -> Option<&str> {
    text.strip_prefix("--repo=").or_else(|| {
        let value = text.strip_prefix("-R")?;
        Some(value.strip_prefix('=').unwrap_or(value))
    })
}

/// A `gh api` call.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct GhApiCommand {
    /// The endpoint, such as `repos/{owner}/{repo}/issues/1/comments`.
    pub endpoint: Option<Arg>,
    /// The `--method` value.
    pub method: Option<Arg>,
    /// The `--field` and `--raw-field` values, each as `name=value`.
    pub fields: Vec<Arg>,
    /// The `--input` value.
    pub input: Option<Arg>,
    /// The `--hostname` value.
    pub hostname: Option<Arg>,
    /// Whether `--help` or `-h` makes the call print its help only.
    pub help: bool,
    /// Whether a word can't be read, so that the call may hold another flag.
    pub unsure: bool,
    /// Whether the call has a plain option after `api` that this parser doesn't know, or a form it doesn't accept,
    /// such as `-i=true`. Always sets `unsure` too.
    pub unknown_option: bool,
}

impl GhApiCommand {
    /// Reports whether the call can change something on GitHub. An unknown part counts as a change.
    #[must_use]
    pub fn is_write(&self) -> bool {
        let Some(endpoint) = self.endpoint.as_ref().and_then(Arg::known) else {
            return true;
        };
        if self.unsure {
            return true;
        }
        if is_graphql(endpoint) {
            return !self.reads_graphql();
        }
        self.shows_write()
    }

    /// Reports whether the readable method, fields or input show a write.
    ///
    /// Returns `true` for an explicit method other than `GET` or `HEAD`, a computed method, or,
    /// with no method, a field or an input. A call to `graphql` whose query only reads gives
    /// `false`. Unlike [`Self::is_write`], this ignores `unsure` and an unknown endpoint.
    #[must_use]
    pub fn shows_write(&self) -> bool {
        if self.reads_graphql() {
            return false;
        }
        match &self.method {
            Some(method) => method
                .known()
                .is_none_or(|name| !matches!(name.to_ascii_uppercase().as_str(), "GET" | "HEAD")),
            // gh sends a POST as soon as there is a body.
            None => !self.fields.is_empty() || self.input.is_some(),
        }
    }

    /// Reports a call to `graphql` whose queries can all be read and hold no mutation.
    fn reads_graphql(&self) -> bool {
        // GraphQL sends reads with POST too, so only the query tells. gh sends the last of several queries, and a
        // query from a file is unknown.
        let is_read = |field: &Arg| {
            field
                .known()
                .is_some_and(|text| !text.starts_with("query=@") && !text.contains("mutation"))
        };
        let mut queries = self.fields.iter().filter(|field| may_be_query(field));
        self.endpoint
            .as_ref()
            .and_then(Arg::known)
            .is_some_and(is_graphql)
            && self.input.is_none()
            && queries.next().is_some_and(is_read)
            && queries.all(is_read)
    }

    /// Reports a call that surely opens a pull request: a `POST` to `repos/<owner>/<repo>/pulls`.
    ///
    /// The owner and the repository can be computed. A computed method, or an endpoint that is one variable, gives
    /// `false`. So does a call that only prints its help, when every word is read.
    ///
    /// # Examples
    ///
    /// ```
    /// use byte_stack_core::shell::{Arg, parse_gh_api};
    ///
    /// let creates = |args: &[&str]| {
    ///     let args: Vec<Arg> = args.iter().copied().map(Arg::literal).collect();
    ///     parse_gh_api(&args).is_some_and(|call| call.creates_pull_request())
    /// };
    /// assert!(creates(&["api", "repos/o/r/pulls", "-f", "title=x"]));
    /// assert!(!creates(&["api", "repos/o/r/pulls"]));
    /// ```
    #[must_use]
    pub fn creates_pull_request(&self) -> bool {
        if self.help && !self.unsure {
            return false;
        }
        let posts = match &self.method {
            Some(method) => method
                .known()
                .is_some_and(|name| name.eq_ignore_ascii_case("POST")),
            None => !self.fields.is_empty() || self.input.is_some(),
        };
        posts && self.endpoint.as_ref().is_some_and(is_pulls)
    }

    /// Returns the last value of a field, such as `base`.
    #[must_use]
    pub fn field(&self, name: &str) -> Option<Arg> {
        self.fields.iter().rev().find_map(|field| {
            let value = field.text.strip_prefix(name)?.strip_prefix('=')?;
            Some(field.after(field.text.len() - value.len()))
        })
    }
}

/// Reports the endpoint that lists the pull requests of a repository, and opens one on a `POST`.
fn is_pulls(endpoint: &Arg) -> bool {
    let text = endpoint.text.as_str();
    let path = match text.split_once("://") {
        Some((_, rest)) => rest.split_once('/').map_or("", |(_, path)| path),
        None => text,
    };
    // GitHub Enterprise has its API below `/api/v3`.
    let path = path.trim_start_matches('/');
    let path = path.strip_prefix("api/v3/").unwrap_or(path);
    let path = path.split(['?', '#']).next().unwrap_or_default();
    let Some(repo) = path
        .trim_end_matches('/')
        .strip_suffix("/pulls")
        .and_then(|path| path.strip_prefix("repos/"))
    else {
        return false;
    };
    // One variable or substitution can hold both the owner and the name.
    let parts = repo.split('/').collect::<Vec<_>>();
    parts.iter().all(|part| !part.is_empty())
        && (parts.len() == 2 || (endpoint.known().is_none() && repo.contains(['$', '`'])))
}

fn is_graphql(endpoint: &str) -> bool {
    endpoint.trim_start_matches('/').split('?').next() == Some("graphql")
}

/// Reports a field that is a GraphQL query, or whose name only the shell knows.
fn may_be_query(field: &Arg) -> bool {
    let name = field.text.split_once('=').map(|(name, _)| name);
    let is_plain = |name: &str| {
        name.chars()
            .all(|c| c.is_ascii_alphanumeric() || "_-[]".contains(c))
    };
    name == Some("query") || (field.known().is_none() && !name.is_some_and(is_plain))
}

const API_METHOD: [&str; 2] = ["-X", "--method"];
const API_FIELDS: [&str; 4] = ["-f", "--raw-field", "-F", "--field"];
/// The other `gh api` options that take the next word.
const API_VALUES: [&str; 11] = [
    "--input",
    "-H",
    "--header",
    "-q",
    "--jq",
    "-t",
    "--template",
    "-p",
    "--preview",
    "--cache",
    "--hostname",
];
/// The `gh api` switches that take no separate value word. Matches `gh api --help` of `gh` 2.108.0.
const API_SWITCHES: [&str; 9] = [
    "--allow-escape-sequences",
    "-i",
    "--include",
    "--paginate",
    "--silent",
    "--slurp",
    "--verbose",
    "--help",
    "-h",
];

/// Reads the arguments after `gh`. Returns `None` when the call is no `gh api`.
///
/// # Examples
///
/// ```
/// use byte_stack_core::shell::{Arg, parse_gh_api};
///
/// let args = ["api", "repos/o/r/issues/1/comments", "-f", "body=Done"].map(Arg::literal);
/// assert!(parse_gh_api(&args).is_some_and(|call| call.is_write()));
/// ```
#[must_use]
pub fn parse_gh_api(args: &[Arg]) -> Option<GhApiCommand> {
    let mut call = GhApiCommand::default();
    let mut words = args.iter();
    let mut found_api = false;
    while let Some(word) = words.next() {
        let text = word.text.as_str();
        if !text.starts_with('-') || text == "-" {
            if word.known() != Some("api") {
                return None;
            }
            found_api = true;
            break;
        }
        if text == "--" {
            call.unsure = true;
            continue;
        }
        let is_known = call.parse_flag(word, &mut words);
        // The value of a computed word can hold more flags.
        call.unsure |= !is_known || word.known().is_none();
    }
    if !found_api {
        return None;
    }
    let mut in_flags = true;
    while let Some(word) = words.next() {
        let text = word.text.as_str();
        if !in_flags || !text.starts_with('-') || text == "-" {
            if let Some(endpoint) = &call.endpoint {
                // A second endpoint is an error in gh, unless one of the two comes from an expansion.
                call.unsure |= endpoint.known().is_none() || word.known().is_none();
            } else {
                call.unsure |= word.splits;
                call.endpoint = Some(word.clone());
            }
        } else if text == "--" {
            in_flags = false;
        } else {
            let is_known = call.parse_flag(word, &mut words);
            let is_plain = word.known().is_some();
            // The value of a computed word can hold more flags.
            call.unsure |= !is_known || !is_plain;
            call.unknown_option |= !is_known && is_plain;
        }
    }
    call.help &= !call.unsure;
    Some(call)
}

impl GhApiCommand {
    /// Parses one flag token (`--name`, `--name=value`, or short flags). Returns `false` when it holds an unknown flag.
    fn parse_flag<'a>(&mut self, word: &Arg, words: &mut impl Iterator<Item = &'a Arg>) -> bool {
        let text = word.text.as_str();
        if text.starts_with("--") {
            let (name, attached) = match text.split_once('=') {
                Some((name, value)) => (name, Some(word.after(text.len() - value.len()))),
                None => (text, None),
            };
            self.flag(name, attached, words)
        } else {
            self.short_flags(word, words)
        }
    }

    /// Reads one flag, and its value when it takes one.
    fn flag<'a>(
        &mut self,
        name: &str,
        attached: Option<Arg>,
        words: &mut impl Iterator<Item = &'a Arg>,
    ) -> bool {
        let is_method = API_METHOD.contains(&name);
        let is_field = API_FIELDS.contains(&name);
        if name == "--help" {
            self.help = attached.is_none_or(|value| is_on(&format!("={}", value.text)));
            return true;
        }
        // `-h=false` leaves a `=` for the next round, which makes the call unsure.
        self.help |= name == "-h";
        if !is_method && !is_field && !API_VALUES.contains(&name) {
            return API_SWITCHES.contains(&name);
        }
        let value = attached.or_else(|| words.next().cloned());
        // A missing or splitting value can hide or add flags.
        self.unsure |= value.as_ref().is_none_or(|value| value.splits);
        if is_method {
            self.method = value;
        } else if is_field {
            self.fields.extend(value);
        } else if name == "--input" {
            self.input = value;
        } else if name == "--hostname" {
            self.hostname = value;
        }
        true
    }

    /// Reads one word of short flags, such as `-iX`. The first flag with a value takes the rest or the next word.
    fn short_flags<'a>(&mut self, word: &Arg, words: &mut impl Iterator<Item = &'a Arg>) -> bool {
        for (at, letter) in word.text.char_indices().skip(1) {
            let rest = &word.text[at + letter.len_utf8()..];
            // `-X=POST` and `-XPOST` mean the same.
            let value = rest.strip_prefix('=').unwrap_or(rest);
            let attached = (!rest.is_empty()).then(|| word.after(word.text.len() - value.len()));
            let name = format!("-{letter}");
            let is_known = self.flag(&name, attached, words);
            // After an unknown letter, the rest of the word can mean anything.
            if !API_SWITCHES.contains(&name.as_str()) {
                return is_known;
            }
        }
        true
    }
}
