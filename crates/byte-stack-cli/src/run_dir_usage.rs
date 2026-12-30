//! Measures the run folders below a runs root.

use std::collections::HashSet;
use std::fmt::Write;
use std::fs::Metadata;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

use byte_stack_core::rx::is_printable;
use byte_stack_core::safety::FixedError;
use serde_json::{Value, json};

use crate::args::{Spec, Stop};
use crate::context::Context;
use crate::outcome::{Outcome, plain_json};

const TOOL: &str = "run_dir_usage";
const HELP: &str = include_str!("help/run_dir_usage.txt");

const SPEC: Spec = Spec {
    flags: &["--json"],
    values: &["--max-gb", "--top"],
    lists: &[],
};

const BUILD_DIRS: [&str; 19] = [
    "target",
    "node_modules",
    "build",
    "dist",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".cache",
    ".cargo",
    ".rustup",
    ".npm",
    ".pnpm-store",
    ".yarn",
    ".gradle",
    ".m2",
    "tmp",
    ".tmp",
];

/// Bytes in one GiB.
const GIB: f64 = 1_073_741_824.0;

/// A byte count that counts each file once. Each run folder, each build folder and the root have their own, so a hard
/// link that another tally holds never hides bytes from this one.
#[derive(Debug, Default)]
struct Tally {
    bytes: u64,
    seen: HashSet<(u64, u64)>,
}

impl Tally {
    fn add(&mut self, file: &Metadata) {
        if file.nlink() > 1 && !self.seen.insert((file.dev(), file.ino())) {
            return;
        }
        self.bytes += file.len();
    }
}

#[derive(Debug)]
struct Folder {
    name: String,
    bytes: u64,
}

#[derive(Debug)]
struct Report {
    root: String,
    limit: u64,
    total: u64,
    runs: Vec<Folder>,
    builds: Vec<Folder>,
}

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let parsed = SPEC
        .parse(args, false)
        .and_then(|args| args.exactly::<1>().map(str_first).map(|root| (root, args)));
    let (root, args) = match parsed {
        Ok(parsed) => parsed,
        Err(stop @ Stop::Help) => return stop.outcome(TOOL, HELP),
        Err(Stop::Usage) => {
            let error = FixedError::new("unknown or missing arguments; run with --help for usage");
            return Outcome::failed(TOOL, &error);
        }
    };
    let measured = limits(args.value("--max-gb"), args.value("--top"))
        .and_then(|(limit, top)| measure(&context.path(&root), limit, top));
    match measured {
        Ok(report) => {
            let is_over = report.runs.iter().any(|run| run.bytes > report.limit);
            let text = if args.has("--json") {
                report.to_json()
            } else {
                report.describe()
            };
            Outcome::printed(text + "\n").with_code(i32::from(is_over))
        }
        Err(error) => Outcome::failed(TOOL, &error),
    }
}

fn str_first([first]: [&str; 1]) -> String {
    first.to_owned()
}

#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_sign_loss,
    reason = "the limit is checked to be positive, and a fraction of a byte does not count"
)]
fn limits(max_gb: Option<&str>, top: Option<&str>) -> Result<(u64, usize), FixedError> {
    let limit = max_gb
        .unwrap_or("1")
        .trim()
        .parse()
        .ok()
        .filter(|limit: &f64| limit.is_finite() && *limit > 0.0)
        .ok_or(FixedError::new(
            "--max-gb must be a finite number greater than 0",
        ))?;
    let top = top
        .unwrap_or("10")
        .trim()
        .parse()
        .map_err(|_error| FixedError::new("--top must be a whole number, 0 or more"))?;
    Ok(((limit * GIB) as u64, top))
}

/// Lists a folder. One that went away during the scan is empty. Any other error stops the scan, because a partial
/// measurement must not pass.
fn entries(folder: &Path) -> io::Result<Vec<(PathBuf, String, Metadata)>> {
    let listed = match folder.read_dir() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        listed => listed?,
    };
    let mut found = Vec::new();
    for entry in listed {
        let entry = entry?;
        let info = match entry.metadata() {
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            info => info?,
        };
        let name = entry.file_name().to_string_lossy().into_owned();
        found.push((entry.path(), name, info));
    }
    Ok(found)
}

/// Measures one run folder. A build folder in it is measured whole, with every build folder further down.
fn run_bytes(
    run: PathBuf,
    root: &Path,
    total: &mut Tally,
    builds: &mut Vec<Folder>,
) -> io::Result<u64> {
    let mut tally = Tally::default();
    let mut found: Vec<(String, Tally)> = Vec::new();
    let mut stack = vec![(run, None)];
    while let Some((folder, build)) = stack.pop() {
        for (path, name, info) in entries(&folder)? {
            if info.is_dir() {
                let build = build.or_else(|| {
                    BUILD_DIRS.contains(&name.as_str()).then(|| {
                        let below = path.strip_prefix(root).unwrap_or(&path);
                        found.push((below.to_string_lossy().into_owned(), Tally::default()));
                        found.len() - 1
                    })
                });
                stack.push((path, build));
            } else if info.is_file() {
                tally.add(&info);
                total.add(&info);
                if let Some((_, build)) = build.and_then(|at| found.get_mut(at)) {
                    build.add(&info);
                }
            }
        }
    }
    builds.extend(found.into_iter().map(|(name, tally)| Folder {
        name,
        bytes: tally.bytes,
    }));
    Ok(tally.bytes)
}

fn measure(root: &Path, limit: u64, top: usize) -> Result<Report, FixedError> {
    let no_folder = FixedError::new("the runs root is not a directory");
    let root: PathBuf = std::path::absolute(root)
        .map_err(|_error| no_folder.clone())?
        .components()
        .collect();
    let info = root
        .symlink_metadata()
        .map_err(|_error| no_folder.clone())?;
    if info.is_symlink() {
        return Err(FixedError::new(
            "the runs root is a symlink; pass the directory it points to",
        ));
    }
    if !info.is_dir() {
        return Err(no_folder);
    }
    scan(&root, limit, top).map_err(|_error| {
        FixedError::new(
            "could not read every directory and file under the runs root; the measurement is incomplete",
        )
    })
}

fn scan(root: &Path, limit: u64, top: usize) -> io::Result<Report> {
    let mut total = Tally::default();
    let (mut runs, mut builds) = (Vec::new(), Vec::new());
    root.read_dir()?;
    for (path, name, info) in entries(root)? {
        if info.is_dir() {
            let bytes = run_bytes(path, root, &mut total, &mut builds)?;
            runs.push(Folder { name, bytes });
        } else if info.is_file() {
            total.add(&info);
        }
    }
    let heaviest = |a: &Folder, b: &Folder| b.bytes.cmp(&a.bytes).then_with(|| a.name.cmp(&b.name));
    runs.sort_by(heaviest);
    builds.sort_by(heaviest);
    builds.truncate(top);
    Ok(Report {
        root: root.to_string_lossy().into_owned(),
        limit,
        total: total.bytes,
        runs,
        builds,
    })
}

#[expect(
    clippy::cast_precision_loss,
    reason = "the text shows two decimals of a GiB"
)]
fn gib(bytes: u64) -> f64 {
    bytes as f64 / GIB
}

/// Writes a number like Python's `format(value, "g")`: six digits, without zeros at the end.
fn short(value: f64) -> String {
    let trim = |text: &str| {
        let is_fraction = text.contains('.');
        let text = if is_fraction {
            text.trim_end_matches('0')
        } else {
            text
        };
        text.trim_end_matches('.').to_owned()
    };
    let rounded = format!("{value:.5e}");
    let (digits, power) = rounded.split_once('e').unwrap_or((&rounded, "0"));
    match power.parse::<i32>().unwrap_or_default() {
        power @ -4..=5 => {
            let places = usize::try_from(5 - power).unwrap_or_default();
            trim(&format!("{value:.places$}"))
        }
        power => {
            let sign = if power < 0 { '-' } else { '+' };
            format!("{}e{sign}{:02}", trim(digits), power.abs())
        }
    }
}

impl Report {
    fn over(&self) -> Vec<&str> {
        self.runs
            .iter()
            .filter(|run| run.bytes > self.limit)
            .map(|run| run.name.as_str())
            .collect()
    }

    fn to_json(&self) -> String {
        let runs: Vec<Value> = self
            .runs
            .iter()
            .map(
                |run| json!({"name": run.name, "bytes": run.bytes, "over": run.bytes > self.limit}),
            )
            .collect();
        let builds: Vec<Value> = self
            .builds
            .iter()
            .map(|build| json!({"path": build.name, "bytes": build.bytes}))
            .collect();
        let report = json!({
            "root": self.root, "max_bytes": self.limit, "total_bytes": self.total,
            "run_dirs": runs, "build_dirs": builds, "over": self.over(),
        });
        plain_json(&report)
    }

    fn describe(&self) -> String {
        let mut text = format!(
            "runs root: {} (limit {} GiB per run dir)",
            one_line(&self.root),
            short(gib(self.limit))
        );
        for run in &self.runs {
            let mark = if run.bytes > self.limit { "  OVER" } else { "" };
            let _ = write!(
                text,
                "\n  {:8.2} GiB  {}{mark}",
                gib(run.bytes),
                one_line(&run.name)
            );
        }
        let _ = write!(
            text,
            "\ntotal: {:.2} GiB in {} run dirs",
            gib(self.total),
            self.runs.len()
        );
        if !self.builds.is_empty() {
            text.push_str("\nheaviest build dirs:");
        }
        for build in &self.builds {
            let _ = write!(
                text,
                "\n  {:8.2} GiB  {}",
                gib(build.bytes),
                one_line(&build.name)
            );
        }
        let over = self.over();
        if !over.is_empty() {
            let _ = write!(
                text,
                "\nover the limit: {}\nMove build output out of these run dirs before the next round; delete it only \
                 with authorization.",
                one_line(&over.join(", "))
            );
        }
        text
    }
}

/// Escapes what is not printable, so that the name of a folder can't look like another line of the report.
fn one_line(name: &str) -> String {
    name.chars()
        .map(|ch| {
            if is_printable(ch.encode_utf8(&mut [0; 4])) {
                ch.to_string()
            } else {
                ch.escape_unicode().to_string()
            }
        })
        .collect()
}
