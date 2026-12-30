//! `extract-assets write` on a file system without hard links, and with a second writer.

use std::fs;
use std::io;
use std::os::unix::fs::symlink;
use std::path::Path;
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use byte_stack_cli::{Context, Input};
use byte_stack_core::fs_safe::{Fs, FsCall};
use serde_json::{Value, json};

use crate::harness::{Printed, context, tool};
use crate::temp::Temp;

const TARGET: &str = ".byte-stack/references/python-style.md";
const CONTENT: &str = "# Python style\n\nFollow Ruff formatting and 100-character line limits.\n";
/// Linux error number of an operation that the file system does not have.
const ENOTSUP: i32 = 95;
/// How long one writer waits for the other.
const WAIT: Duration = Duration::from_secs(10);

/// A reference candidate.
fn reference(key: &str, content: &str) -> Value {
    json!({
        "id": format!("references/{key}"),
        "category": "convention",
        "kind": "references",
        "key": key,
        "provenance": [{"path": "ruff.toml", "key": "lint.select"}],
        "rationale": "Distills repo linter configuration.",
        "content": content,
    })
}

/// A workflow candidate, which `extract-assets` hands to the playbook writer.
fn workflow() -> Value {
    json!({
        "id": "workflows/lint.md",
        "category": "workflow",
        "kind": "workflows",
        "key": "lint.md",
        "provenance": [{"path": "ruff.toml", "key": "lint.select"}],
        "payload": {
            "title": "Lint",
            "steps": ["Run ruff check before pushing changes"],
            "verification": ["Ruff exits 0"],
        },
    })
}

fn prepare(repo: &Temp) {
    repo.write("ruff.toml", "[lint]\nselect = [\"E\"]\n");
    repo.commit_all();
}

/// Approves and writes the candidates, with `--force` for each when asked.
fn approve(repo: &Path, fs: Fs, code: i32, candidates: &[Value], force: bool) -> Printed {
    let input = json!({"schema_version": 1, "candidates": candidates});
    let context = Context {
        fs,
        input: Input::Bytes(input.to_string().into_bytes()),
        ..context(repo)
    };
    let mut args = vec!["extract-assets", "write", "--stdin", "--json"];
    for candidate in candidates {
        let id = candidate["id"].as_str().expect("an id");
        args.extend(["--approve", id]);
        if force {
            args.extend(["--force", id]);
        }
    }
    tool(&context, code, &args)
}

/// Writes one approved reference with a file system that has no hard links.
fn write(repo: &Temp, code: i32, before_link: fn(&Path) -> io::Result<()>) -> Printed {
    prepare(repo);
    let (fs, mock) = Fs::new_mocked();
    let target = repo.path().join(TARGET);
    mock.before(FsCall::Link, move || {
        before_link(&target)?;
        Err(io::Error::from_raw_os_error(ENOTSUP))
    });
    let candidate = reference("python-style.md", CONTENT);
    approve(repo.path(), fs, code, &[candidate], false)
}

#[test]
fn without_hard_links_the_file_is_still_written() {
    let repo = Temp::new();
    let printed = write(&repo, 0, |_target| Ok(()));
    assert_eq!(printed.json()["results"][0]["status"], "create");
    let written = fs::read_to_string(repo.path().join(TARGET)).expect("the reference");
    assert_eq!(written, CONTENT);
    assert_eq!(repo.names(".byte-stack/references"), ["python-style.md"]);
}

#[test]
fn a_file_that_appears_during_the_write_is_a_conflict() {
    let repo = Temp::new();
    let printed = write(&repo, 3, |target| fs::write(target, "# By hand\n"));
    assert_eq!(printed.json()["results"][0]["status"], "conflict");
    let kept = fs::read(repo.path().join(TARGET)).expect("the file");
    assert_eq!(kept, b"# By hand\n");
    assert_eq!(repo.names(".byte-stack/references"), ["python-style.md"]);
}

#[test]
fn a_symlink_that_appears_during_the_write_is_not_followed() {
    let repo = Temp::new();
    let outside = repo.write("outside.md", "outside");
    write(&repo, 2, |target| symlink("../../outside.md", target));
    assert_eq!(fs::read(outside).expect("the file"), b"outside");
    let target = repo.path().join(TARGET);
    assert!(target.is_symlink());
    assert_eq!(repo.names(".byte-stack/references"), ["python-style.md"]);
}

#[test]
fn a_forced_write_keeps_an_edit_made_after_the_plan() {
    let repo = Temp::new();
    prepare(&repo);
    let target = repo.write(TARGET, "# Reviewed\n");
    let (fs, mock) = Fs::new_mocked();
    let edited = target.clone();
    mock.before(FsCall::Read, move || fs::write(&edited, "# By hand\n"));
    let candidate = reference("python-style.md", CONTENT);
    let printed = approve(repo.path(), fs, 3, &[candidate], true);
    assert_eq!(printed.json()["results"][0]["status"], "conflict");
    assert_eq!(printed.json()["results"][0]["written"], false);
    assert_eq!(fs::read(target).expect("the file"), b"# By hand\n");
}

#[test]
fn a_conflict_during_the_write_does_not_stop_the_next_candidate() {
    let repo = Temp::new();
    prepare(&repo);
    let (fs, mock) = Fs::new_mocked();
    let taken = repo.path().join(".byte-stack/workflows/lint.md");
    let appears = taken.clone();
    mock.before(FsCall::Link, move || fs::write(&appears, "# By hand\n"));
    let candidates = [workflow(), reference("python-style.md", CONTENT)];
    let printed = approve(repo.path(), fs, 3, &candidates, false).json();
    assert_eq!(printed["results"][0]["status"], "conflict");
    assert_eq!(printed["results"][0]["written"], false);
    assert_eq!(printed["results"][1]["status"], "create");
    assert_eq!(printed["results"][1]["written"], true);
    assert_eq!(fs::read(taken).expect("the file"), b"# By hand\n");
    assert!(repo.path().join(TARGET).is_file());
}

#[test]
fn the_same_workflow_that_appears_during_the_write_is_unchanged() {
    let first = Temp::new();
    prepare(&first);
    approve(first.path(), Fs::native(), 0, &[workflow()], false);
    let rendered = fs::read(first.path().join(".byte-stack/workflows/lint.md")).expect("the file");

    let repo = Temp::new();
    prepare(&repo);
    let (fs, mock) = Fs::new_mocked();
    let appears = repo.path().join(".byte-stack/workflows/lint.md");
    mock.before(FsCall::Link, move || fs::write(&appears, &rendered));
    let printed = approve(repo.path(), fs, 0, &[workflow()], false).json();
    assert_eq!(printed["results"][0]["status"], "unchanged");
    assert_eq!(printed["results"][0]["written"], false);
    assert_eq!(printed["results"][0]["diff"], "");
}

#[test]
fn a_second_forced_writer_waits_and_then_reports_a_conflict() {
    let repo = Temp::new();
    prepare(&repo);
    let target = repo.write(TARGET, "# Reviewed\n");
    let (at_replace, first_ready) = mpsc::channel();
    let (at_lock, second_ready) = mpsc::channel();

    // The first writer stops just before its replacement, until the second one asks for the lock.
    let (first_fs, mock) = Fs::new_mocked();
    mock.before(FsCall::Replace, move || {
        at_replace.send(()).map_err(io::Error::other)?;
        second_ready.recv_timeout(WAIT).map_err(io::Error::other)
    });
    let (second_fs, mock) = Fs::new_mocked();
    mock.before(FsCall::Flock, move || {
        at_lock.send(()).map_err(io::Error::other)
    });
    let folder = repo.path().to_owned();
    let first = thread::spawn(move || {
        let candidate = reference("python-style.md", "# First\n");
        approve(&folder, first_fs, 0, &[candidate], true);
    });
    first_ready.recv_timeout(WAIT).expect("the first writer");
    let candidate = reference("python-style.md", "# Second\n");
    let printed = approve(repo.path(), second_fs, 3, &[candidate], true);
    first.join().expect("the first writer");
    assert_eq!(printed.json()["results"][0]["status"], "conflict");
    assert_eq!(fs::read(target).expect("the file"), b"# First\n");
    assert_eq!(repo.names(".byte-stack/references"), ["python-style.md"]);
}
