//! `extract-assets write` on a file system without hard links, and with a second writer.

use std::fs;
use std::io;
use std::os::unix::fs::symlink;
use std::path::Path;

use byte_stack_cli::{Context, Input};
use byte_stack_core::fs_safe::{Fs, FsCall};
use serde_json::json;

use crate::harness::{Printed, context, tool};
use crate::temp::Temp;

const ID: &str = "references/python-style.md";
const TARGET: &str = ".byte-stack/references/python-style.md";
const CONTENT: &str = "# Python style\n\nFollow Ruff formatting and 100-character line limits.\n";
/// Linux error number of an operation that the file system does not have.
const ENOTSUP: i32 = 95;

/// Writes one approved reference with a file system that has no hard links.
fn write(repo: &Temp, code: i32, before_link: fn(&Path) -> io::Result<()>) -> Printed {
    repo.write("ruff.toml", "[lint]\nselect = [\"E\"]\n");
    repo.commit_all();
    let candidate = json!({
        "id": ID,
        "category": "convention",
        "kind": "references",
        "key": "python-style.md",
        "provenance": [{"path": "ruff.toml", "key": "lint.select"}],
        "rationale": "Distills repo linter configuration.",
        "content": CONTENT,
    });
    let input = json!({"schema_version": 1, "candidates": [candidate]});
    let (fs, mock) = Fs::new_mocked();
    let target = repo.path().join(TARGET);
    mock.before(FsCall::Link, move || {
        before_link(&target)?;
        Err(io::Error::from_raw_os_error(ENOTSUP))
    });
    let context = Context {
        fs,
        input: Input::Bytes(input.to_string().into_bytes()),
        ..context(repo.path())
    };
    let args = [
        "extract-assets",
        "write",
        "--stdin",
        "--json",
        "--approve",
        ID,
    ];
    tool(&context, code, &args)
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
