//! Finds the pull requests that a tool call opens.

use std::path::PathBuf;

use byte_stack_core::git::Git;
use byte_stack_core::hook::{HookInput, JsonObject, McpArgs};
use byte_stack_core::proc::EnvMap;
use byte_stack_core::shell::{
    Arg, GhApiCommand, GhPost, ShellContext, SimpleCommand, gh_readings, parse_gh_api,
    parse_gh_post, parse_simple_commands,
};
use serde_json::Value;

/// How the name of a script that opens a pull request ends.
const WRAPPER_SUFFIX: &str = "pr-create.sh";

/// T3 Code's tool that opens a pull request.
const T3_TOOL: &str = "pull_request_create";

/// `gh api` fills these in from the repository of its folder.
const OWN_PULLS: [&str; 2] = ["repos/{owner}/{repo}/pulls", "repos/:owner/:repo/pulls"];

/// The branch that a pull request goes to.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Base {
    /// The default branch of the repository.
    Default,
    Named(String),
    /// Only the shell or GitHub knows it.
    Unknown,
}

impl Base {
    fn of(value: Option<&Arg>) -> Self {
        value.map_or(Self::Default, |value| {
            value
                .known()
                .map_or(Self::Unknown, |name| Self::Named(name.to_owned()))
        })
    }
}

/// A pull request that is about to be opened.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct NewPr {
    /// The folder that the call runs in, or `None` when it is unknown.
    repo: Option<PathBuf>,
    base: Base,
}

impl NewPr {
    /// Reports a branch that surely changes documentation only.
    pub(crate) fn is_docs_only(&self, git: &Git) -> bool {
        let Some(repo) = &self.repo else { return false };
        let base = match &self.base {
            Base::Default => None,
            Base::Named(name) => Some(name.as_str()),
            Base::Unknown => return false,
        };
        git.is_docs_only(repo, base).unwrap_or(false)
    }

    /// Returns the ID of the commit at `HEAD`, or the folder when Git does not know one.
    pub(crate) fn commit(&self, git: &Git) -> String {
        self.repo.as_ref().map_or_else(String::new, |repo| {
            git.head_sha(repo)
                .unwrap_or_else(|_| repo.to_string_lossy().into_owned())
        })
    }
}

/// Lists the pull requests that a tool call opens. A command that can't be read opens none.
pub(crate) fn new_prs(input: &HookInput, env: &EnvMap) -> Vec<NewPr> {
    // A relative folder would be looked up from the hook's own folder.
    let cwd = input.tool_cwd().filter(|cwd| cwd.is_absolute());
    if let Some(args) = input.mcp_tool_args(T3_TOOL) {
        let base = match args {
            McpArgs::Known(args) => t3_base(&args),
            McpArgs::Unreadable => Base::Unknown,
        };
        return vec![NewPr { repo: cwd, base }];
    }
    let context = ShellContext {
        cwd,
        home: crate::folder(env, "HOME"),
    };
    let analysis = input
        .tool_command()
        .and_then(|command| parse_simple_commands(command, &context).ok());
    let mut prs = Vec::new();
    for command in analysis.iter().flat_map(|analysis| &analysis.commands) {
        if let Some(base) = opened_by(command) {
            let pr = NewPr {
                repo: command.cwd.clone(),
                base,
            };
            if !prs.contains(&pr) {
                prs.push(pr);
            }
        }
    }
    prs
}

fn t3_base(args: &JsonObject) -> Base {
    // With these, the pull request is about another branch than the one of the folder, or about another machine.
    if ["head", "environmentId"]
        .iter()
        .any(|key| args.contains_key(*key))
    {
        return Base::Unknown;
    }
    match args.get("base") {
        None => Base::Default,
        Some(Value::String(name)) => Base::Named(name.clone()),
        Some(_) => Base::Unknown,
    }
}

/// Returns the base of the pull request that a command opens, or `None` when it opens none.
fn opened_by(command: &SimpleCommand) -> Option<Base> {
    let base = named_base(command)?;
    // `gh` reads its repository and its host from these too.
    let is_elsewhere = ["GH_REPO", "GH_HOST"]
        .iter()
        .any(|name| command.env.contains_key(*name));
    Some(if is_elsewhere { Base::Unknown } else { base })
}

fn named_base(command: &SimpleCommand) -> Option<Base> {
    let (program, args) = command.script().or_else(|| command.argv.split_first())?;
    if program.text.ends_with(WRAPPER_SUFFIX) {
        // A wrapper hands its arguments to `gh pr create`.
        let words: Vec<Arg> = ["pr", "create"]
            .map(Arg::literal)
            .into_iter()
            .chain(args.iter().cloned())
            .collect();
        return Some(parse_gh_post(&words).map_or(Base::Unknown, |post| base_of(&post)));
    }
    if command.name() != Some("gh") {
        return None;
    }
    let readings = gh_readings(args);
    let mut base: Option<Base> = None;
    for reading in readings.iter() {
        let Some(found) = gh_base(reading) else {
            continue;
        };
        match &base {
            None => base = Some(found),
            Some(prev) if *prev != found => return Some(Base::Unknown),
            Some(_) => {}
        }
    }
    if readings.is_too_many()
        && args
            .iter()
            .any(|arg| matches!(arg.known(), Some("create" | "new" | "api")))
    {
        return Some(Base::Unknown);
    }
    base
}

fn gh_base(args: &[Arg]) -> Option<Base> {
    if let Some(post) = parse_gh_post(args) {
        return (post.command == "pr create" && post.posts()).then(|| base_of(&post));
    }
    let call = parse_gh_api(args).filter(GhApiCommand::creates_pull_request)?;
    let is_own = call
        .endpoint
        .as_ref()
        .and_then(Arg::known)
        .is_some_and(|endpoint| OWN_PULLS.contains(&endpoint.trim_matches('/')));
    // The changes are those of the folder only when nothing names another repository, host, branch or body.
    let is_here = is_own
        && !call.unsure
        && call.input.is_none()
        && call.hostname.is_none()
        && call.field("head").is_none();
    Some(match call.field("base") {
        Some(base) if is_here => Base::of(Some(&base)),
        _ => Base::Unknown,
    })
}

fn base_of(post: &GhPost) -> Base {
    // `$FLAGS` can hold another `--base`. With `--repo` or `--head`, the changes are not those of the folder.
    if post.unsure || post.repo.is_some() || post.head.is_some() {
        return Base::Unknown;
    }
    Base::of(post.base.as_ref())
}
