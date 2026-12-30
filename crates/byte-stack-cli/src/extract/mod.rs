//! Finds what a repository says about how to work in it, and writes the approved parts as byte-stack assets.

mod candidates;
mod dedupe;
mod inventory;
mod signals;
mod sort;
mod write;

use std::path::PathBuf;

use byte_stack_core::assets::Owner;
use byte_stack_core::fs_safe::resolve_lenient;
use byte_stack_core::git::Git;
use byte_stack_core::safety::{Emit, FixedError, Sanitizer};
use serde_json::Value;

use crate::args::{Args, Spec, Stop};
use crate::context::Context;
use crate::outcome::Outcome;
use inventory::Limits;
use sort::Tracked;

const HELP: &str = include_str!("../help/extract_assets.txt");

/// The rules of a candidates file. The text is a part of the program, so it always matches the checks here.
const SCHEMA: &str = include_str!(concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../plugins/byte-stack/skills/extract-assets/references/extract-candidates.schema.json"
));

const DEFAULT_LIMITS: Limits = Limits {
    files: 100,
    bytes: 256 * 1024,
};

const GLOBAL: Spec = Spec {
    flags: &[],
    values: &["--bmode"],
    lists: &[],
};

/// The options of one command. Each command also takes `--bmode`.
fn spec(command: &str) -> Option<Spec> {
    let (flags, values): (&'static [&'static str], &'static [&'static str]) = match command {
        "inventory" => (
            &["--pretty"],
            &["--bmode", "--cwd", "--max-files", "--max-bytes"],
        ),
        "write" => (
            &["--stdin", "--dry-run", "--json"],
            &[
                "--bmode",
                "--cwd",
                "--candidates",
                "--approve",
                "--update",
                "--override-bundled",
                "--allow-duplicate",
                "--force",
            ],
        ),
        "schema" => (&[], &["--bmode"]),
        _ => return None,
    };
    Some(Spec {
        flags,
        values,
        lists: &[],
    })
}

/// The repository, the installed bmode skill, and the rules for output about them.
struct Worktree<'a> {
    context: &'a Context,
    git: Git,
    repo: PathBuf,
    owner: Owner,
    tracked: Vec<Tracked>,
    sanitizer: Sanitizer,
}

impl<'a> Worktree<'a> {
    fn find(
        context: &'a Context,
        bmode: Option<&str>,
        cwd: Option<&str>,
    ) -> Result<Self, FixedError> {
        let bmode = match bmode {
            Some(given) => resolve_lenient(&context.path(given)),
            None => context.bmode()?.to_path_buf(),
        };
        if !bmode.join("SKILL.md").is_file() || !bmode.join("playbooks").is_dir() {
            return Err(FixedError::new(
                "missing bmode skill directory (expected SKILL.md and playbooks/); install byte-stack or pass --bmode DIR",
            ));
        }
        let git = context.git();
        let repo = git
            .checkout(&context.path(cwd.unwrap_or(".")))
            .map_err(|error| error.fixed())?
            .ok_or(FixedError::new("run extract-assets inside a Git worktree"))?;
        let files = git.ls_files_s_z(&repo).map_err(|error| error.fixed())?;
        let tracked = files
            .into_iter()
            .map(|(mode, path)| match path.into_os_string().into_string() {
                Ok(path) => Ok(Tracked { path, mode }),
                Err(_) => Err(FixedError::new("a tracked path is not valid UTF-8")),
            })
            .collect::<Result<_, _>>()?;
        let sanitizer = Sanitizer::new(Some(&repo), Some(&bmode), &[]);
        Ok(Self {
            context,
            git,
            repo,
            owner: Owner::new(&bmode, &bmode),
            tracked,
            sanitizer,
        })
    }

    /// Cleans everything that a command prints about the repository.
    fn emit(&self, payload: &Value, form: Emit) -> Vec<u8> {
        let mut out = Vec::new();
        self.sanitizer
            .emit(&mut out, payload, form)
            .expect("a write to memory does not fail");
        out
    }
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let (command, bmode, args) = match parse(args) {
        Ok(parsed) => parsed,
        Err((stop, tool)) => return stop.outcome(&tool, HELP),
    };
    let tool = format!("extract-assets {command}");
    let answer = match command {
        "inventory" => match limits(&args) {
            Ok(limits) => list(context, bmode.as_deref(), &args, limits),
            Err(stop) => return stop.outcome(&tool, HELP),
        },
        "write" => write::run(context, bmode.as_deref(), &args),
        _ => Ok(Outcome::printed(SCHEMA)),
    };
    answer.unwrap_or_else(|error| Outcome::failed(&tool, &error))
}

type Parsed<'a> = (&'a str, Option<String>, Args);

fn parse(args: &[String]) -> Result<Parsed<'_>, (Stop, String)> {
    let wrong = |stop| (stop, "extract-assets".to_owned());
    let global = GLOBAL.parse(args, true).map_err(wrong)?;
    let at = args.len() - global.words.len();
    let (command, rest) = args[at..].split_first().ok_or(wrong(Stop::Usage))?;
    let spec = spec(command).ok_or(wrong(Stop::Usage))?;
    let wrong = |stop| (stop, format!("extract-assets {command}"));
    let parsed = spec.parse(rest, false).map_err(wrong)?;
    parsed.no_words().map_err(wrong)?;
    if command == "write" && parsed.has("--candidates") == parsed.has("--stdin") {
        return Err(wrong(Stop::Usage));
    }
    let bmode = parsed.value("--bmode").or(global.value("--bmode"));
    let bmode = bmode.map(str::to_owned);
    Ok((command, bmode, parsed))
}

fn limits(args: &Args) -> Result<Limits, Stop> {
    let limit = |name, default| {
        let Some(given) = args.value(name) else {
            return Ok(default);
        };
        let limit = given.trim().parse().ok().filter(|&limit: &u64| limit > 0);
        limit.ok_or(Stop::Usage)
    };
    Ok(Limits {
        files: limit("--max-files", DEFAULT_LIMITS.files)?,
        bytes: limit("--max-bytes", DEFAULT_LIMITS.bytes)?,
    })
}

fn list(
    context: &Context,
    bmode: Option<&str>,
    args: &Args,
    limits: Limits,
) -> Result<Outcome, FixedError> {
    let worktree = Worktree::find(context, bmode, args.value("--cwd"))?;
    let form = if args.has("--pretty") {
        Emit::Json
    } else {
        Emit::CompactJson
    };
    let found = inventory::inventory(&worktree, limits)?;
    Ok(Outcome::printed(worktree.emit(&found, form)))
}
