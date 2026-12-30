//! Reads what a `gh` call would post.

use super::analyze::{Arg, ArgKind};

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
    /// Whether `gh pr create --dry-run` only prints the post.
    pub dry_run: bool,
    /// Whether a word can't be read, so that the call may hold another title, body or flag.
    pub unsure: bool,
}

impl GhPost {
    /// Reports whether the call can post. A `--dry-run` counts only when every word is read.
    #[must_use]
    pub const fn posts(&self) -> bool {
        !self.dry_run || self.unsure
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
/// The `gh pr create` options that take the next word, other than the title and body.
const VALUES: [&str; 19] = [
    "-a",
    "--assignee",
    "-B",
    "--base",
    "-H",
    "--head",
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
    "-R",
    "--repo",
];
/// The short `gh pr create` flags without a value: `--draft`, `--fill`, `--web`.
const SWITCHES: &str = "dfw";

#[derive(Clone, Copy)]
enum Field {
    Title,
    Body,
    BodyFile,
}

const FIELDS: [(&str, char, Field); 3] = [
    ("--title", 't', Field::Title),
    ("--body", 'b', Field::Body),
    ("--body-file", 'F', Field::BodyFile),
];

fn short_field(letter: char) -> Option<Field> {
    FIELDS
        .iter()
        .find(|(_, short, _)| *short == letter)
        .map(|&(_, _, field)| field)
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
    let (command, rest) = command_words(args);
    let &(_, _, command) = POSTS
        .iter()
        .find(|&&(group, verb, _)| command == [group, verb])?;
    let mut post = GhPost {
        command,
        title: None,
        body: None,
        body_file: None,
        dry_run: false,
        unsure: false,
    };
    let creates = command == "pr create";
    let mut words = rest.iter().copied();
    while let Some(word) = words.next() {
        let text = word.text.as_str();
        if word.kind != ArgKind::Literal {
            // `$FLAGS` or `$(...)` can hold any flag.
            post.unsure = true;
            continue;
        }
        if text == "--" {
            break;
        }
        if let Some(value) = text.strip_prefix("--dry-run") {
            // The last one wins, as in gh.
            post.dry_run =
                creates && matches!(value, "" | "=true" | "=1" | "=t" | "=T" | "=TRUE" | "=True");
        } else if text.starts_with("--") {
            let (name, attached) = match text.split_once('=') {
                Some((name, value)) => (name, Some(word.after(text.len() - value.len()))),
                None => (text, None),
            };
            if let Some(&(_, _, field)) = FIELDS.iter().find(|(long, _, _)| *long == name) {
                let value = attached.or_else(|| words.next().cloned());
                post.set(field, value);
            } else if creates && attached.is_none() && VALUES.contains(&name) {
                words.next();
            }
        } else if text.starts_with('-') {
            post.short_flags(word, creates, &mut words);
        }
    }
    Some(post)
}

impl GhPost {
    fn set(&mut self, field: Field, value: Option<Arg>) {
        let Some(value) = value else { return };
        *match field {
            Field::Title => &mut self.title,
            Field::Body => &mut self.body,
            Field::BodyFile => &mut self.body_file,
        } = Some(value);
    }

    /// Reads one word of short flags, such as `-dt`. The first flag with a value takes the rest or the next word.
    fn short_flags<'a>(
        &mut self,
        word: &Arg,
        creates: bool,
        words: &mut impl Iterator<Item = &'a Arg>,
    ) {
        for (at, letter) in word.text.char_indices().skip(1) {
            let field = short_field(letter);
            let takes_value =
                field.is_some() || (creates && VALUES.contains(&&*format!("-{letter}")));
            if takes_value {
                let end = at + letter.len_utf8();
                let value = if end < word.text.len() {
                    // `-t=x` and `-tx` mean the same.
                    let end = end + usize::from(word.text[end..].starts_with('='));
                    Some(word.after(end))
                } else {
                    words.next().cloned()
                };
                if let Some(field) = field {
                    self.set(field, value);
                }
                return;
            }
            if creates && !SWITCHES.contains(letter) {
                self.unsure = true;
                return;
            }
        }
    }
}

/// Splits the first two plain words from the rest.
fn command_words(args: &[Arg]) -> (Vec<&str>, Vec<&Arg>) {
    let mut command = Vec::new();
    let mut words = args.iter();
    while command.len() < 2
        && let Some(word) = words.next()
    {
        if matches!(word.text.as_str(), "-R" | "--repo") {
            words.next();
        } else if !word.text.starts_with('-') {
            command.push(word.known().unwrap_or_default());
        }
    }
    (command, words.collect())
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
    /// Whether a word can't be read, so that the call may hold another flag.
    pub unsure: bool,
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
        if endpoint.trim_start_matches('/').split('?').next() == Some("graphql") {
            // GraphQL sends reads with POST too, so only the query tells. gh sends the last of several queries, and a
            // query from a file is unknown.
            let mut queries = self.fields.iter().filter(|field| may_be_query(field));
            let is_read = |field: &Arg| {
                field
                    .known()
                    .is_some_and(|text| !text.starts_with("query=@") && !text.contains("mutation"))
            };
            return self.input.is_some()
                || !queries.next().is_some_and(is_read)
                || !queries.all(is_read);
        }
        match &self.method {
            Some(method) => method
                .known()
                .is_none_or(|name| !matches!(name.to_ascii_uppercase().as_str(), "GET" | "HEAD")),
            // gh sends a POST as soon as there is a body.
            None => !self.fields.is_empty() || self.input.is_some(),
        }
    }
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
const API_SWITCHES: [&str; 7] = [
    "-i",
    "--include",
    "--paginate",
    "--silent",
    "--slurp",
    "--verbose",
    "--help",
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
    let at = args.iter().position(|word| !word.text.starts_with('-'))?;
    if args[at].known() != Some("api") {
        return None;
    }
    let mut call = GhApiCommand {
        // A computed flag before `api` can hold anything.
        unsure: args[..at].iter().any(|word| word.known().is_none()),
        ..GhApiCommand::default()
    };
    let mut words = args[at + 1..].iter();
    let mut in_flags = true;
    while let Some(word) = words.next() {
        let text = word.text.as_str();
        if !in_flags || !text.starts_with('-') || text == "-" {
            if call.endpoint.is_none() {
                call.endpoint = Some(word.clone());
            } else {
                // A second endpoint is an error in gh, unless it comes from an expansion.
                call.unsure |= word.known().is_none();
            }
        } else if text == "--" {
            in_flags = false;
        } else {
            // The value of a computed word can hold more flags.
            call.unsure |= word.known().is_none();
            if text.starts_with("--") {
                let (name, attached) = match text.split_once('=') {
                    Some((name, value)) => (name, Some(word.after(text.len() - value.len()))),
                    None => (text, None),
                };
                call.flag(name, attached, &mut words);
            } else {
                call.short_flags(word, &mut words);
            }
        }
    }
    Some(call)
}

impl GhApiCommand {
    /// Reads one flag, and its value when it takes one.
    fn flag<'a>(
        &mut self,
        name: &str,
        attached: Option<Arg>,
        words: &mut impl Iterator<Item = &'a Arg>,
    ) {
        let is_method = API_METHOD.contains(&name);
        let is_field = API_FIELDS.contains(&name);
        if !is_method && !is_field && !API_VALUES.contains(&name) {
            self.unsure |= !API_SWITCHES.contains(&name);
            return;
        }
        let value = attached.or_else(|| words.next().cloned());
        if is_method {
            self.method = value;
        } else if is_field {
            self.fields.extend(value);
        } else if name == "--input" {
            self.input = value;
        }
    }

    /// Reads one word of short flags, such as `-iX`. The first flag with a value takes the rest or the next word.
    fn short_flags<'a>(&mut self, word: &Arg, words: &mut impl Iterator<Item = &'a Arg>) {
        for (at, letter) in word.text.char_indices().skip(1) {
            let rest = &word.text[at + letter.len_utf8()..];
            // `-X=POST` and `-XPOST` mean the same.
            let value = rest.strip_prefix('=').unwrap_or(rest);
            let attached = (!rest.is_empty()).then(|| word.after(word.text.len() - value.len()));
            let name = format!("-{letter}");
            self.flag(&name, attached, words);
            // After an unknown letter, the rest of the word can mean anything.
            if !API_SWITCHES.contains(&name.as_str()) {
                return;
            }
        }
    }
}
