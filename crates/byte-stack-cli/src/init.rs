//! Creates the asset folders of a repository.

use std::fmt::Write;
use std::fs::{self, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};

use byte_stack_core::assets::KINDS;
use byte_stack_core::safety::FixedError;

use crate::args::Spec;
use crate::context::Context;
use crate::outcome::Outcome;

const TOOL: &str = "init";
const HELP: &str = "usage: byte-stack init

Creates .byte-stack/ with the folders playbooks, workflows, references and scripts in the current Git worktree.
A new folder gets a .gitkeep file. Nothing that exists is changed.
";

pub(crate) fn run(context: &Context, args: &[String]) -> Outcome {
    let parsed = Spec::default().parse(args, false);
    if let Err(stop) = parsed.and_then(|args| args.no_words()) {
        return stop.outcome(TOOL, HELP);
    }
    match initialize(context) {
        Ok(text) => Outcome::printed(text),
        Err(error) => Outcome::failed(TOOL, &error),
    }
}

/// Reports whether anything is at a path. A symlink counts, also one that leads nowhere.
fn is_present(path: &Path) -> Result<bool, FixedError> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(FixedError::from_io(&error)),
    }
}

fn expect(
    path: &Path,
    is_right: impl Fn(&fs::Metadata) -> bool,
    wrong: FixedError,
) -> Result<(), FixedError> {
    if is_present(path)? && !path.symlink_metadata().is_ok_and(|found| is_right(&found)) {
        return Err(wrong);
    }
    Ok(())
}

fn expect_folder(path: &Path) -> Result<(), FixedError> {
    let wrong =
        FixedError::new("an asset folder's place holds a symlink or a file; it has to be a folder");
    expect(path, fs::Metadata::is_dir, wrong)
}

fn expect_file(path: &Path) -> Result<(), FixedError> {
    let wrong = FixedError::new("a .gitkeep is not a regular file");
    expect(path, fs::Metadata::is_file, wrong)
}

/// Turns "it exists already" into `false`: another run can create the same path at the same time.
fn created(result: io::Result<()>) -> Result<bool, FixedError> {
    match result {
        Ok(()) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(error) => Err(FixedError::from_io(&error)),
    }
}

fn initialize(context: &Context) -> Result<String, FixedError> {
    let top = context
        .git()
        .worktree_root(&context.cwd)
        .map_err(|_error| FixedError::new("run init inside the target Git worktree"))?;
    let root = top.join(".byte-stack");
    let kinds: Vec<PathBuf> = KINDS.iter().map(|kind| root.join(kind.as_str())).collect();
    // Every place is checked before the first folder is made, so a refused run changes nothing.
    for folder in std::iter::once(&root).chain(&kinds) {
        expect_folder(folder)?;
    }
    for folder in &kinds {
        expect_file(&folder.join(".gitkeep"))?;
    }
    let mut made = Vec::new();
    for folder in std::iter::once(&root).chain(&kinds) {
        if created(fs::create_dir(folder))? {
            made.push(folder.clone());
        } else {
            expect_folder(folder)?;
        }
    }
    for folder in &kinds {
        let mut entries = folder
            .read_dir()
            .map_err(|error| FixedError::from_io(&error))?;
        if entries.next().is_some() {
            continue;
        }
        let keep = folder.join(".gitkeep");
        let opened = OpenOptions::new().write(true).create_new(true).open(&keep);
        if created(opened.map(drop))? {
            made.push(keep);
        } else {
            expect_file(&keep)?;
        }
    }
    if made.is_empty() {
        return Ok(format!("Already initialized: {}\n", root.display()));
    }
    let mut text = String::new();
    for path in made {
        let _ = writeln!(text, "Created {}", path.display());
    }
    Ok(text)
}
