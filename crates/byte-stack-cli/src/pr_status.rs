//! Reads a pull request from GitHub and says what stands between its head commit and a merge.

use std::cmp::Reverse;
use std::collections::{BTreeMap, HashSet};
use std::fmt::Write;
use std::time::Duration;

use byte_stack_core::proc::{gh, time_limit};
use byte_stack_core::rx::{lines, strip};
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use crate::args::Spec;
use crate::context::Context;
use crate::outcome::{Outcome, plain_json};

const TOOL: &str = "pr_review_status";
const HELP: &str = include_str!("help/pr_review_status.txt");
const QUERY: &str = include_str!("pr_review_threads.graphql");

const SPEC: Spec = Spec {
    flags: &["--json"],
    values: &["--repo"],
    lists: &[],
};

/// The query for a large pull request takes a few seconds. `BYTE_STACK_GH_TIMEOUT` changes the limit.
const GH_TIMEOUT: Duration = Duration::from_secs(60);

/// The longest first line of a thread that the report shows, in characters.
const FIRST_LINE: usize = 200;

const RUNNING: [&str; 5] = ["QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"];
const FAILED: [&str; 6] = [
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
];

const MALFORMED: FixedError = FixedError::new("GitHub's answer does not have the expected form");

/// One pull request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Target {
    pub(crate) owner: String,
    pub(crate) name: String,
    pub(crate) number: u64,
}

/// An unresolved review thread.
#[derive(Clone, Debug)]
struct Thread {
    id: String,
    place: String,
    outdated: bool,
    author: String,
    first_line: String,
    url: String,
}

/// A review or a comment to read in full. A comment has no state.
#[derive(Clone, Debug)]
struct Remark {
    author: String,
    state: Option<String>,
    url: String,
    body: String,
}

/// What GitHub says about the head commit of a pull request.
#[derive(Clone, Debug)]
pub(crate) struct Review {
    pub(crate) url: String,
    pub(crate) head: String,
    pub(crate) blockers: Vec<String>,
    /// The checks that count, each with its result.
    pub(crate) checks: Vec<String>,
    pub(crate) decision: Option<String>,
    pub(crate) merge_state: Option<String>,
    mergeable: Option<String>,
    state: String,
    draft: bool,
    running: Vec<String>,
    failed: Vec<String>,
    threads: Vec<Thread>,
    reviews: Vec<Remark>,
    comments: Vec<Remark>,
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let parsed = SPEC
        .parse(args, false)
        .and_then(|args| Ok((args.exactly().map(|[pr]| pr.to_owned())?, args)));
    let (pr, args) = match parsed {
        Ok(parsed) => parsed,
        Err(stop) => return stop.outcome(TOOL, HELP),
    };
    let review = Target::find(context, &pr, args.value("--repo"))
        .and_then(|target| Review::fetch(context, &target));
    match review {
        Ok(review) => {
            let text = if args.has("--json") {
                plain_json(&review.to_json())
            } else {
                review.describe()
            };
            let code = i32::from(!review.blockers.is_empty());
            Outcome::printed(text + "\n").with_code(code)
        }
        Err(error) => Outcome::failed(TOOL, &error),
    }
}

fn is_name(text: &str) -> bool {
    !text.is_empty()
        && text
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'-'))
}

/// Reads a pull request's number: at most ten digits after its leading zeros, and not zero.
pub(crate) fn number(text: &str) -> Option<u64> {
    let digits = text.trim_start_matches('0');
    let is_number = (1..=10).contains(&digits.len()) && digits.bytes().all(|b| b.is_ascii_digit());
    is_number.then(|| digits.parse().ok()).flatten()
}

impl Target {
    fn from_url(text: &str) -> Option<Self> {
        let path = text.strip_prefix("https://github.com/")?;
        let path = path.strip_suffix('/').unwrap_or(path);
        let parts: Vec<&str> = path.split('/').collect();
        let [owner, name, "pull", given] = parts.as_slice() else {
            return None;
        };
        (is_name(owner) && is_name(name) && given.len() <= 10).then_some(())?;
        Some(Self {
            owner: (*owner).to_owned(),
            name: (*name).to_owned(),
            number: number(given)?,
        })
    }

    /// Finds a pull request by its URL, or by its number and a repository. Without `repo`, `gh` names the repository of
    /// the current checkout.
    pub(crate) fn find(
        context: &Context,
        pr: &str,
        repo: Option<&str>,
    ) -> Result<Self, FixedError> {
        if let Some(target) = Self::from_url(pr) {
            return Ok(target);
        }
        let number = number(pr).ok_or(FixedError::new(
            "expected a PR number or a https://github.com/OWNER/NAME/pull/N URL",
        ))?;
        let repo = match repo.filter(|repo| !repo.is_empty()) {
            Some(repo) => repo.to_owned(),
            None => ask(
                context,
                &[
                    "repo",
                    "view",
                    "--json",
                    "nameWithOwner",
                    "-q",
                    ".nameWithOwner",
                ],
            )
            .map_err(|error| {
                FixedError::new(
                    "gh could not name the current repository: pass --repo OWNER/NAME. ",
                )
                .joined(&error)
            })?,
        };
        match strip(&repo).split_once('/') {
            Some((owner, name)) if is_name(owner) && is_name(name) => Ok(Self {
                owner: owner.to_owned(),
                name: name.to_owned(),
                number,
            }),
            _ => Err(FixedError::new("expected --repo OWNER/NAME")),
        }
    }
}

fn ask(context: &Context, args: &[&str]) -> Result<String, FixedError> {
    let limit = time_limit(&context.env, "BYTE_STACK_GH_TIMEOUT", GH_TIMEOUT);
    gh(&context.runner, args, &context.env, limit)
}

/// Returns a field that must be there. It can be `null`.
fn field<'a>(value: &'a Value, name: &str) -> Result<&'a Value, FixedError> {
    value.get(name).ok_or(MALFORMED)
}

fn text(value: &Value, name: &str) -> Result<String, FixedError> {
    let text = field(value, name)?.as_str().ok_or(MALFORMED)?;
    Ok(text.to_owned())
}

/// Returns a text, or `None` for `null` or a field that is not there.
fn maybe(value: &Value, name: &str) -> Result<Option<String>, FixedError> {
    match value.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) => Ok(Some(text.clone())),
        Some(_) => Err(MALFORMED),
    }
}

fn flag(value: &Value, name: &str) -> Result<bool, FixedError> {
    field(value, name)?.as_bool().ok_or(MALFORMED)
}

fn nodes(connection: &Value) -> Result<&[Value], FixedError> {
    let nodes = field(connection, "nodes")?.as_array().ok_or(MALFORMED)?;
    Ok(nodes)
}

/// Reports whether a connection has more nodes than the query returned.
fn has_more(connection: &Value, page: &str) -> Result<bool, FixedError> {
    flag(field(connection, "pageInfo")?, page)
}

/// Returns the login of a node's author. A deleted account has none, and GitHub shows it as `ghost`.
fn author(node: &Value) -> Result<String, FixedError> {
    let author = node.get("author").unwrap_or(&Value::Null);
    Ok(maybe(author, "login")?.unwrap_or_else(|| "ghost".to_owned()))
}

/// Returns a body without its HTML comments and without white space at the ends of its lines.
fn readable(body: &str) -> String {
    let mut kept = String::with_capacity(body.len());
    let mut rest = body;
    while let Some(open) = rest.find("<!--") {
        let Some(len) = rest[open + 4..].find("-->") else {
            break;
        };
        kept.push_str(&rest[..open]);
        rest = &rest[open + 4 + len + 3..];
    }
    kept.push_str(rest);
    let trimmed: Vec<&str> = lines(strip(&kept)).into_iter().map(str::trim_end).collect();
    trimmed.join("\n")
}

/// What makes two check runs the same check, also after a rerun.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum CheckKey {
    Workflow {
        id: String,
        event: String,
        name: String,
    },
    App {
        slug: String,
        name: String,
    },
}

/// A check run that has a key and a number.
#[derive(Debug)]
struct Attempt {
    node: usize,
    number: u64,
    /// The workflow run that it belongs to. GitHub keeps all attempts of a run in one suite and lists only the latest.
    /// Any other check run is alone, which its place in the list says.
    run: (bool, u64),
    skipped: bool,
}

fn check_key(run: &Value) -> Result<Option<CheckKey>, FixedError> {
    let suite = run.get("checkSuite").unwrap_or(&Value::Null);
    let workflow_run = suite.get("workflowRun").unwrap_or(&Value::Null);
    let workflow = workflow_run.get("workflow").unwrap_or(&Value::Null);
    let name = maybe(run, "name")?.unwrap_or_default();
    if workflow.is_object() {
        return Ok(Some(CheckKey::Workflow {
            // Only compared, so any JSON value can be an id.
            id: workflow["id"].to_string(),
            event: maybe(workflow_run, "event")?.unwrap_or_default(),
            name,
        }));
    }
    // The app's name alone would put the checks of different workflows together.
    let slug = maybe(suite.get("app").unwrap_or(&Value::Null), "slug")?;
    Ok(slug
        .filter(|slug| !slug.is_empty() && slug != "github-actions")
        .map(|slug| CheckKey::App { slug, name }))
}

/// Finds the check runs that a newer run replaced.
///
/// The winner of a key is the workflow run with the newest check run that did not skip. Every check run of that key in
/// that workflow run counts, so sibling jobs with one name all report. A skipped run never replaces another one.
fn replaced(contexts: &[Value]) -> Result<HashSet<usize>, FixedError> {
    let mut groups: BTreeMap<CheckKey, Vec<Attempt>> = BTreeMap::new();
    for (node, run) in contexts.iter().enumerate() {
        if text(run, "__typename")? != "CheckRun" {
            continue;
        }
        let number = run.get("databaseId").and_then(Value::as_u64);
        let (Some(key), Some(number)) = (check_key(run)?, number) else {
            continue;
        };
        let workflow_run = &run["checkSuite"]["workflowRun"];
        let run_id = workflow_run["workflow"]
            .is_object()
            .then(|| workflow_run["databaseId"].as_u64())
            .flatten();
        groups.entry(key).or_default().push(Attempt {
            node,
            number,
            run: run_id.map_or((false, node as u64), |id| (true, id)),
            skipped: maybe(run, "status")?.as_deref() == Some("COMPLETED")
                && maybe(run, "conclusion")?.as_deref() == Some("SKIPPED"),
        });
    }
    let mut old = HashSet::new();
    for group in groups.values() {
        let newest = group
            .iter()
            .min_by_key(|attempt| (attempt.skipped, Reverse(attempt.number)));
        let winner = newest.map(|attempt| attempt.run);
        old.extend(
            group
                .iter()
                .filter(|attempt| Some(attempt.run) != winner)
                .map(|attempt| attempt.node),
        );
    }
    Ok(old)
}

/// The checks of the head commit.
#[derive(Debug, Default)]
struct Checks {
    seen: Vec<String>,
    running: Vec<String>,
    failed: Vec<String>,
}

impl Checks {
    fn read(contexts: &[Value]) -> Result<Self, FixedError> {
        let replaced = replaced(contexts)?;
        let mut checks = Self::default();
        for (at, context) in contexts.iter().enumerate() {
            if replaced.contains(&at) {
                continue;
            }
            let (name, result, is_running, is_failed) =
                if text(context, "__typename")? == "CheckRun" {
                    let status = text(context, "status")?;
                    let conclusion = maybe(context, "conclusion")?;
                    let is_running = RUNNING.contains(&status.as_str());
                    let is_failed = conclusion
                        .as_deref()
                        .is_some_and(|conclusion| FAILED.contains(&conclusion));
                    let result = conclusion.filter(|text| !text.is_empty()).unwrap_or(status);
                    (text(context, "name")?, result, is_running, is_failed)
                } else {
                    let state = text(context, "state")?;
                    let is_running = matches!(state.as_str(), "PENDING" | "EXPECTED");
                    let is_failed = matches!(state.as_str(), "FAILURE" | "ERROR");
                    (text(context, "context")?, state, is_running, is_failed)
                };
            let shown = format!("{name} ({})", result.to_lowercase());
            checks.seen.push(shown.clone());
            if is_running {
                checks.running.push(name);
            } else if is_failed {
                checks.failed.push(shown);
            }
        }
        Ok(checks)
    }
}

impl Review {
    /// Reads a pull request from GitHub.
    pub(crate) fn fetch(context: &Context, target: &Target) -> Result<Self, FixedError> {
        // -F would send an owner or a name such as 2048 as a number.
        let answer = ask(
            context,
            &[
                "api",
                "graphql",
                "-f",
                &format!("query={QUERY}"),
                "-f",
                &format!("owner={}", target.owner),
                "-f",
                &format!("name={}", target.name),
                "-F",
                &format!("number={}", target.number),
            ],
        )?;
        let answer: Value = serde_json::from_str(&answer).map_err(|_error| MALFORMED)?;
        let pr = field(field(field(&answer, "data")?, "repository")?, "pullRequest")?;
        if pr.is_null() {
            return Err(FixedError::new(
                "GitHub did not find the pull request: check the number and the repository",
            ));
        }
        Self::assess(pr)
    }

    fn assess(pr: &Value) -> Result<Self, FixedError> {
        let head = text(pr, "headRefOid")?;
        let url = text(pr, "url")?;
        // Both go into a command line that the user runs, so neither may hold anything else.
        let is_sha = (40..=64).contains(&head.len())
            && head
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'));
        if !is_sha || Target::from_url(&url).is_none() {
            return Err(MALFORMED);
        }
        let commit = nodes(field(pr, "commits")?)?
            .first()
            .map(|node| field(node, "commit"))
            .transpose()?
            .unwrap_or(&Value::Null);
        let contexts = match commit.get("statusCheckRollup") {
            None | Some(Value::Null) => None,
            Some(rollup) => Some(field(rollup, "contexts")?),
        };
        let pages = [
            contexts.map(|contexts| (contexts, "hasNextPage")),
            Some((field(pr, "reviews")?, "hasPreviousPage")),
            Some((field(pr, "reviewThreads")?, "hasNextPage")),
            Some((field(pr, "latestOpinionatedReviews")?, "hasNextPage")),
        ];
        for (connection, page) in pages.into_iter().flatten() {
            if has_more(connection, page)? {
                return Err(FixedError::new(
                    "this PR has more checks, reviews or threads than one query returns; review it on GitHub",
                ));
            }
        }
        let since = maybe(commit, "committedDate")?.unwrap_or_default();
        let checks = Checks::read(contexts.map_or(Ok(&[][..]), nodes)?)?;
        let is_open = text(pr, "state")? == "OPEN";
        let mut review = Self {
            url,
            blockers: Vec::new(),
            state: text(pr, "state")?,
            draft: flag(pr, "isDraft")?,
            mergeable: maybe(pr, "mergeable")?.filter(|_| is_open),
            merge_state: maybe(pr, "mergeStateStatus")?.filter(|_| is_open),
            decision: maybe(pr, "reviewDecision")?,
            checks: checks.seen,
            running: checks.running,
            failed: checks.failed,
            threads: threads(field(pr, "reviewThreads")?)?,
            reviews: reviews(field(pr, "reviews")?, &head)?,
            comments: comments(field(pr, "comments")?, &since)?,
            head,
        };
        let asked = requested_changes(field(pr, "latestOpinionatedReviews")?)?;
        if !asked.is_empty() {
            // Without a branch rule that needs a review, GitHub can leave its decision empty. Each reviewer's last word
            // still counts.
            review.decision = Some("CHANGES_REQUESTED".to_owned());
        }
        review.blockers = review.find_blockers(&asked);
        Ok(review)
    }

    fn wants_changes(&self) -> bool {
        self.decision.as_deref() == Some("CHANGES_REQUESTED")
    }

    fn find_blockers(&self, asked: &[String]) -> Vec<String> {
        let mut found = Vec::new();
        if self.state != "OPEN" {
            found.push(format!("the PR is {}", self.state.to_lowercase()));
        }
        if self.draft {
            found.push("the PR is a draft".to_owned());
        }
        match self.mergeable.as_deref() {
            Some("CONFLICTING") => found.push("the PR has a merge conflict".to_owned()),
            Some("UNKNOWN") => {
                found
                    .push("GitHub has not worked out yet whether the PR merges cleanly".to_owned());
            }
            _ => {}
        }
        if self.merge_state.as_deref() == Some("BEHIND") {
            found.push(
                "the branch is behind its base, and a branch rule needs it up to date".to_owned(),
            );
        }
        if !self.running.is_empty() {
            found.push(format!("checks still running: {}", self.running.join(", ")));
        }
        if !self.failed.is_empty() {
            found.push(format!("checks failed: {}", self.failed.join(", ")));
        }
        if self.wants_changes() {
            let mut text = "a reviewer requested changes".to_owned();
            if !asked.is_empty() {
                let _ = write!(text, ": {}", asked.join(", "));
            }
            found.push(text);
        }
        if !self.threads.is_empty() {
            found.push(format!(
                "{} unresolved review thread(s)",
                self.threads.len()
            ));
        }
        found
    }

    pub(crate) fn to_json(&self) -> Value {
        let threads: Vec<Value> = self
            .threads
            .iter()
            .map(|thread| {
                json!({
                    "id": thread.id, "place": thread.place, "outdated": thread.outdated,
                    "author": thread.author, "first_line": thread.first_line, "url": thread.url,
                })
            })
            .collect();
        let reviews: Vec<Value> = self
            .reviews
            .iter()
            .map(|r| json!({"author": r.author, "state": r.state, "url": r.url, "body": r.body}))
            .collect();
        let comments: Vec<Value> = self
            .comments
            .iter()
            .map(|c| json!({"author": c.author, "url": c.url, "body": c.body}))
            .collect();
        json!({
            "pr": self.url, "head": self.head, "clear": self.blockers.is_empty(), "blockers": self.blockers,
            "threads": threads, "reviews_on_head": reviews, "comments_since_head": comments,
            "state": self.state, "draft": self.draft, "mergeable": self.mergeable,
            "merge_state": self.merge_state, "review_decision": self.decision, "checks": self.checks,
            "running": self.running, "failed": self.failed,
        })
    }

    /// Says what to do about the blockers. `command` names what to run again.
    pub(crate) fn next_steps(&self, command: &str) -> Vec<String> {
        if self.state != "OPEN" {
            let state = self.state.to_lowercase();
            return vec![format!(
                "Stop. The PR is {state}, so there is nothing to merge."
            )];
        }
        let mut steps: Vec<&str> = Vec::new();
        let mut again = format!("Run {command} again.");
        if self.draft {
            steps.push("Stop and ask the user whether the PR is ready.");
            again = format!("When the PR is no longer a draft, run {command} again.");
        }
        let has_conflict = self.mergeable.as_deref() == Some("CONFLICTING");
        let is_behind = self.merge_state.as_deref() == Some("BEHIND") && !has_conflict;
        if has_conflict {
            steps.push(
                "Update the branch from its base, resolve the conflict, push, and wait for the checks.",
            );
        }
        if is_behind {
            steps.push("Update the branch from its base, push, and wait for the checks.");
        }
        if !self.failed.is_empty() || !self.threads.is_empty() || self.wants_changes() {
            steps.push(
                "Fix or answer each finding, resolve its thread, push, and wait for the checks.",
            );
            if self.wants_changes() {
                steps.push(
                    "Ask the reviewer who requested changes to review again. The request blocks until they approve or \
                     someone dismisses it.",
                );
            }
        } else if !self.running.is_empty() && !has_conflict && !is_behind {
            steps.push("Wait for the checks to finish.");
        }
        if self.mergeable.as_deref() == Some("UNKNOWN") {
            steps.push("Wait a few seconds for GitHub to work out whether the PR merges cleanly.");
        }
        if !self.blockers.is_empty() && steps.is_empty() {
            steps.push("Clear each blocker in the list.");
        }
        steps
            .into_iter()
            .map(str::to_owned)
            .chain([again])
            .collect()
    }

    /// Writes everything to read in full: the reviews, the comments and the open threads.
    pub(crate) fn reading(&self) -> String {
        let short = self.head.get(..12).unwrap_or(&self.head);
        let count = match self.reviews.len() {
            0 => "none".to_owned(),
            count => count.to_string(),
        };
        let mut out = format!(
            "PR {} at head {short}\n\nReviews on this head: {count}\n",
            self.url
        );
        for review in &self.reviews {
            let state = review.state.as_deref().unwrap_or_default();
            let body = if review.body.is_empty() {
                "(no body)"
            } else {
                &review.body
            };
            let _ = writeln!(
                out,
                "--- {} {state} {}\n{body}\n",
                review.author, review.url
            );
        }
        if !self.comments.is_empty() {
            let _ = writeln!(
                out,
                "PR comments since the head commit: {}",
                self.comments.len()
            );
        }
        for comment in &self.comments {
            let _ = writeln!(
                out,
                "--- {} {}\n{}\n",
                comment.author, comment.url, comment.body
            );
        }
        if !self.threads.is_empty() {
            out.push_str("Unresolved review threads:\n");
            for thread in &self.threads {
                let outdated = if thread.outdated { " (outdated)" } else { "" };
                let _ = writeln!(
                    out,
                    "- {}{outdated} by {}: {}\n  thread {} {}",
                    thread.place, thread.author, thread.first_line, thread.id, thread.url
                );
            }
            out.push('\n');
        }
        out
    }

    fn describe(&self) -> String {
        let mut out = self.reading();
        if self.blockers.is_empty() {
            out.push_str(
                "CLEAR: nothing blocks a merge. Read every review body above before merging.",
            );
            return out;
        }
        out.push_str("BLOCKED:");
        for blocker in &self.blockers {
            let _ = write!(out, "\n- {blocker}");
        }
        out.push_str("\nNext:");
        for step in self.next_steps("this check") {
            let _ = write!(out, "\n- {step}");
        }
        out
    }
}

/// Names each reviewer whose last word is a request for changes.
fn requested_changes(connection: &Value) -> Result<Vec<String>, FixedError> {
    let mut asked = Vec::new();
    for node in nodes(connection)? {
        if text(node, "state")? == "CHANGES_REQUESTED" {
            asked.push(format!("{} ({})", author(node)?, text(node, "url")?));
        }
    }
    Ok(asked)
}

fn threads(connection: &Value) -> Result<Vec<Thread>, FixedError> {
    let mut found = Vec::new();
    for node in nodes(connection)? {
        if flag(node, "isResolved")? {
            continue;
        }
        let line = [field(node, "line")?, field(node, "originalLine")?]
            .into_iter()
            .find_map(Value::as_u64)
            .map_or_else(|| "None".to_owned(), |line| line.to_string());
        let first = nodes(field(node, "comments")?)?
            .first()
            .unwrap_or(&Value::Null);
        let body = readable(&maybe(first, "body")?.unwrap_or_default());
        found.push(Thread {
            id: text(node, "id")?,
            place: format!("{}:{line}", text(node, "path")?),
            outdated: flag(node, "isOutdated")?,
            author: author(first)?,
            first_line: body
                .split('\n')
                .next()
                .unwrap_or_default()
                .chars()
                .take(FIRST_LINE)
                .collect(),
            url: maybe(first, "url")?.unwrap_or_default(),
        });
    }
    Ok(found)
}

fn reviews(connection: &Value, head: &str) -> Result<Vec<Remark>, FixedError> {
    let mut found = Vec::new();
    for node in nodes(connection)? {
        let commit = maybe(field(node, "commit")?, "oid")?;
        let state = text(node, "state")?;
        if commit.as_deref() == Some(head) && state != "PENDING" {
            found.push(Remark {
                author: author(node)?,
                state: Some(state),
                url: text(node, "url")?,
                body: readable(&maybe(node, "body")?.unwrap_or_default()),
            });
        }
    }
    Ok(found)
}

/// Reads the comments that are not older than the head commit.
fn comments(connection: &Value, since: &str) -> Result<Vec<Remark>, FixedError> {
    let mut found = Vec::new();
    let all = nodes(connection)?;
    for node in all {
        if text(node, "createdAt")?.as_str() >= since {
            found.push(Remark {
                author: author(node)?,
                state: None,
                url: text(node, "url")?,
                body: readable(&maybe(node, "body")?.unwrap_or_default()),
            });
        }
    }
    // Old comments may be cut. A cut one can be newer than the head only when the oldest one that came back is.
    if has_more(connection, "hasPreviousPage")? && found.len() == all.len() {
        return Err(FixedError::new(
            "this PR has more comments since the head commit than one query returns; review it on GitHub",
        ));
    }
    Ok(found)
}
