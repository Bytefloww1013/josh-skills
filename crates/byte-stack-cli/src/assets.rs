//! Finds the assets of a repository and of an installed skill, and checks a run for drift.

use std::fmt::Write;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use byte_stack_core::assets::{
    CheckRequest, DriftReport, Hosts, Kind, Owner, RecordRequest, Recorded, catalog, check_drift,
    expand_playbook, record_manifest, resolve,
};
use byte_stack_core::fs_safe::{AssetError, resolve_lenient};
use byte_stack_core::json::{Style, dumps};
use byte_stack_core::safety::{FixedError, SafeLabel};

use crate::args::{Args, Spec, Stop};
use crate::context::Context;
use crate::outcome::Outcome;

const HELP: &str = include_str!("help/assets.txt");

/// The longest principle that `expand --inline` prints. Each bundled principle is shorter.
const INLINE_LIMIT: u64 = 16 * 1024;

const GLOBAL: Spec = Spec {
    flags: &[],
    values: &["--cwd", "--owner"],
    lists: &[],
};

/// One command and the options that only it takes.
fn spec(command: &str) -> Option<Spec> {
    let (flags, values, lists): (
        &'static [&'static str],
        &'static [&'static str],
        &'static [&'static str],
    ) = match command {
        "list-playbooks" | "list" | "resolve" => (&[], &[], &[]),
        "expand" => (&["--strict", "--inline"], &[], &[]),
        "record" => (&[], &["--out", "--project"], &["--watch"]),
        "root" => (&[], &["--project"], &[]),
        "check" => (
            &["--verbose", "--json"],
            &["--manifest", "--project"],
            &["--scan"],
        ),
        _ => return None,
    };
    Some(Spec {
        flags,
        values,
        lists,
    })
}

/// A checked command line.
struct Request<'a> {
    context: &'a Context,
    cwd: PathBuf,
    owner: Owner,
    args: Args,
}

/// Why a command has no result.
enum Fault {
    Fixed(FixedError),
    UnknownKey(Kind),
}

impl From<FixedError> for Fault {
    fn from(error: FixedError) -> Self {
        Self::Fixed(error)
    }
}

impl From<AssetError> for Fault {
    fn from(error: AssetError) -> Self {
        Self::Fixed(error.reason().clone())
    }
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let (global, command, args) = match parse(args) {
        Ok(parsed) => parsed,
        Err((stop, tool)) => return stop.outcome(&tool, HELP),
    };
    let tool = format!("assets {command}");
    let cwd = context.path(global.value("--cwd").unwrap_or("."));
    let owner = match owner(context, global.value("--owner"), command) {
        Ok(owner) => owner,
        Err(error) => return Outcome::failed(&tool, &error),
    };
    let request = Request {
        context,
        cwd,
        owner,
        args,
    };
    let answer = match command {
        "root" => Ok(root(&request)),
        "resolve" => request.resolve(),
        "expand" => request.expand(),
        "record" => request.record(),
        "check" => request.check(),
        _ => request.list(command),
    };
    match answer {
        Ok(outcome) => outcome,
        Err(Fault::Fixed(error)) => Outcome::failed(&tool, &error),
        Err(Fault::UnknownKey(kind)) => request
            .unknown_key(kind)
            .unwrap_or_else(|error| Outcome::failed(&tool, error.reason())),
    }
}

type Parsed<'a> = (Args, &'a str, Args);

fn parse(args: &[String]) -> Result<Parsed<'_>, (Stop, String)> {
    let wrong = |stop| (stop, "assets".to_owned());
    let global = GLOBAL.parse(args, true).map_err(wrong)?;
    let at = args.len() - global.words.len();
    let (command, rest) = args[at..].split_first().ok_or(wrong(Stop::Usage))?;
    let spec = spec(command).ok_or(wrong(Stop::Usage))?;
    let wrong = |stop| (stop, format!("assets {command}"));
    let parsed = spec.parse(rest, false).map_err(wrong)?;
    let words: Vec<&str> = parsed.words.iter().map(String::as_str).collect();
    let is_kind = |word: &str| Kind::parse(word).is_some();
    let is_right = match (command.as_str(), words.as_slice()) {
        ("list-playbooks" | "root" | "check", []) | ("expand", ["playbooks", _]) => true,
        ("list", [kind]) | ("resolve", [kind, _]) => is_kind(kind),
        ("record", []) => parsed.value("--out").is_some(),
        _ => false,
    };
    if !is_right {
        return Err(wrong(Stop::Usage));
    }
    Ok((global, command, parsed))
}

fn owner(context: &Context, given: Option<&str>, command: &str) -> Result<Owner, FixedError> {
    // `Owner` compares the two folders, so both have to be resolved.
    let bmode = context.bmode().map(resolve_lenient);
    let dir = match given {
        Some(given) => resolve_lenient(&context.path(given)),
        None => bmode.clone()?,
    };
    let skill = dir.join("SKILL.md");
    // `root` matches `check`, which refuses a symlinked SKILL.md. The other commands accept one.
    if !skill.is_file() || (command == "root" && skill.is_symlink()) {
        return Err(FixedError::new("missing installed skill for --owner"));
    }
    Ok(Owner::new(&dir, bmode.as_deref().unwrap_or(&dir)))
}

fn root(request: &Request<'_>) -> Outcome {
    let path = request.owner.dir().display().to_string();
    if path.contains(['\n', '\r']) {
        let error = FixedError::new("cannot print skill directory on one line");
        return Outcome::failed("assets root", &error);
    }
    Outcome::printed(format!("{path}\n"))
}

/// The Claude Code project selects the install. `--cwd` still anchors relative paths and the repository's assets.
fn project(context: &Context, cwd: &Path, given: Option<&str>) -> PathBuf {
    let given = given.or_else(|| context.var("CLAUDE_PROJECT_DIR"));
    cwd.join(given.unwrap_or("."))
}

/// The arguments of a drift check, which the merge gate runs too.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Drift<'a> {
    pub(crate) cwd: &'a Path,
    pub(crate) manifest: Option<&'a Path>,
    /// The paths to scan. Without them, the check scans the manifest's folder.
    pub(crate) scan: Option<&'a [PathBuf]>,
    pub(crate) project: Option<&'a str>,
}

impl Drift<'_> {
    fn check(&self, context: &Context, owner: &Owner) -> Result<DriftReport, AssetError> {
        let project = project(context, self.cwd, self.project);
        let hosts = Hosts::new(&context.runner, &context.env, Some(&project));
        let request = CheckRequest {
            cwd: self.cwd,
            loaded_root: owner.dir(),
            manifest: self.manifest,
            scan: self.scan,
            project: &project,
        };
        check_drift(&hosts, &request)
    }

    /// Checks the installed bmode skill.
    pub(crate) fn check_bmode(&self, context: &Context) -> Result<DriftReport, FixedError> {
        let owner = owner(context, None, "check")?;
        self.check(context, &owner)
            .map_err(|error| error.reason().clone())
    }
}

impl Request<'_> {
    fn word(&self, at: usize) -> &str {
        self.args.words.get(at).map_or("", String::as_str)
    }

    fn kind(&self) -> Kind {
        Kind::parse(self.word(0)).unwrap_or(Kind::Playbooks)
    }

    fn project(&self) -> PathBuf {
        project(self.context, &self.cwd, self.args.value("--project"))
    }

    fn hosts(&self, project: &Path) -> Hosts {
        Hosts::new(&self.context.runner, &self.context.env, Some(project))
    }

    fn paths(&self, option: &str) -> Vec<PathBuf> {
        self.args.all(option).map(PathBuf::from).collect()
    }

    fn list(&self, command: &str) -> Result<Outcome, Fault> {
        let kind = if command == "list" {
            self.kind()
        } else {
            Kind::Playbooks
        };
        let found = catalog(
            &self.context.git(),
            Some(&self.cwd),
            kind,
            &self.owner,
            None,
        )?;
        let (mut out, mut err) = (String::new(), String::new());
        for (key, entry) in &found.entries {
            let _ = writeln!(out, "{key}\t{}\t{}", entry.trigger, entry.source.as_str());
        }
        for item in &found.broken {
            // A file name is input, so an unusual one is left out.
            let (origin, name) = match item.name.strip_prefix("bundled ") {
                Some(name) => ("bundled ", name),
                None => ("", item.name.as_str()),
            };
            let name = SafeLabel::new(name);
            let name = name.as_ref().map_or("a file", SafeLabel::as_str);
            let _ = writeln!(err, "warning: skipped {origin}{name}: {}", item.error);
        }
        Ok(Outcome::printed(out).with_err(err))
    }

    fn resolve(&self) -> Result<Outcome, Fault> {
        let kind = self.kind();
        let git = self.context.git();
        let (source, path) = resolve(&git, Some(&self.cwd), kind, self.word(1), &self.owner)?
            .ok_or(Fault::UnknownKey(kind))?;
        Ok(Outcome::printed(format!(
            "{}\t{}\n",
            source.as_str(),
            path.display()
        )))
    }

    fn expand(&self) -> Result<Outcome, Fault> {
        let project = self.project();
        let found = expand_playbook(
            &self.hosts(&project),
            &self.cwd,
            self.word(1),
            &self.owner,
            &project,
        )?
        .ok_or(Fault::UnknownKey(Kind::Playbooks))?;
        let mut out = format!("{}\t{}\n", found.source.as_str(), found.path.display());
        let mut missing = Vec::new();
        for skill in &found.skills {
            let _ = if let Some(path) = &skill.path {
                writeln!(
                    out,
                    "{}\t{}\tinstalled\t{}",
                    skill.section,
                    skill.skill,
                    path.display()
                )
            } else {
                missing.push(skill.skill.to_string());
                writeln!(out, "{}\t{}\tmissing", skill.section, skill.skill)
            };
        }
        if self.args.has("--inline") {
            out.push('\n');
            out.push_str(&found.inline(INLINE_LIMIT)?);
            if !out.ends_with('\n') {
                out.push('\n');
            }
        }
        let outcome = Outcome::printed(out);
        if self.args.has("--strict") && !missing.is_empty() {
            let text = format!("missing declared skill(s): {}\n", missing.join(", "));
            return Ok(outcome.with_code(1).with_err(text));
        }
        Ok(outcome)
    }

    fn record(&self) -> Result<Outcome, Fault> {
        let project = self.project();
        let recorded = record_manifest(
            &self.hosts(&project),
            &RecordRequest {
                cwd: &self.cwd,
                loaded_root: self.owner.dir(),
                out: Path::new(self.args.value("--out").unwrap_or_default()),
                watch: &self.paths("--watch"),
                project: &project,
                now: SystemTime::now(),
            },
        )?;
        Ok(match recorded {
            Recorded::Written(path, manifest) => Outcome::printed(format!(
                "recorded\t{}\t{}\t{}\n",
                path.display(),
                manifest.files.len(),
                manifest.watched.len()
            )),
            Recorded::Superseded(entry) => {
                Outcome::printed(format!("superseded by: {}\n", entry.describe()))
                    .with_code(1)
                    .with_err(
                        "assets record: the current install replaced the loaded root. Re-read the listed files from \
                         the new root, then run record, resolve and check with the new root's byte-stack program.\n",
                    )
            }
        })
    }

    fn check(&self) -> Result<Outcome, Fault> {
        let scan = self.args.has("--scan").then(|| self.paths("--scan"));
        let given = Drift {
            cwd: &self.cwd,
            manifest: self.args.value("--manifest").map(Path::new),
            scan: scan.as_deref(),
            project: self.args.value("--project"),
        };
        let report = given.check(self.context, &self.owner)?;
        let mut text = if self.args.has("--json") {
            dumps(&report.to_json(), Style::SORTED)
        } else {
            report.describe(self.args.has("--verbose"))
        };
        text.push('\n');
        Ok(Outcome::printed(text).with_code(i32::from(report.has_drift())))
    }

    /// Lists the keys that exist. A file that can't be read is reported instead, because it may be the one.
    fn unknown_key(&self, kind: Kind) -> Result<Outcome, AssetError> {
        let mut found = catalog(
            &self.context.git(),
            Some(&self.cwd),
            kind,
            &self.owner,
            None,
        )?;
        let broken = found
            .broken
            .iter()
            .position(|item| !item.error.is_place_fault());
        if let Some(at) = broken {
            return Err(found.broken.swap_remove(at).error);
        }
        let keys: Vec<&str> = found.entries.keys().map(String::as_str).collect();
        let keys = if keys.is_empty() {
            "(none)".to_owned()
        } else {
            keys.join(", ")
        };
        let text = format!("unknown {} key. Available: {keys}\n", kind.as_str());
        Ok(Outcome::default().with_code(1).with_err(text))
    }
}
