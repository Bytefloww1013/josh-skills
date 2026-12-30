//! `capture-playbook write` while something else changes the target.

use std::fs;
use std::os::unix::fs::symlink;
use std::path::Path;
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use byte_stack_cli::{Context, Input};
use byte_stack_core::fs_safe::{Fs, FsCall};
use serde_json::json;

use crate::harness::{context, tool};
use crate::temp::Temp;

/// Linux error numbers: an I/O error, and an operation that the file system does not have.
const EIO: i32 = 5;
const ENOTSUP: i32 = 95;
const TARGET: &str = ".byte-stack/playbooks/release-notes.md";

fn payload(title: &str) -> Input {
    let payload = json!({
        "schema_version": 1,
        "kind": "playbooks",
        "key": "release-notes.md",
        "title": title,
        "use_when": "Prepare release notes for a tagged version.",
        "prerequisites": ["Clean working tree on main"],
        "steps": ["Find the previous tag with git describe", "Group commits into features and fixes"],
        "verification": ["Confirm every cited commit exists in git log"],
        "guardrails": ["Never push tags without maintainer confirmation"],
    });
    Input::Bytes(payload.to_string().into_bytes())
}

fn repo() -> (Temp, Context) {
    let repo = Temp::new();
    repo.commit_all();
    let context = Context {
        input: payload("Release notes"),
        ..context(repo.path())
    };
    (repo, context)
}

#[test]
fn a_failed_lock_stops_the_write_unless_the_file_system_has_no_locks() {
    for (errno, code) in [(EIO, 2), (ENOTSUP, 0)] {
        let (repo, context) = repo();
        let (fs, mock) = Fs::new_mocked();
        mock.fail(FsCall::Flock, errno);
        let context = Context { fs, ..context };
        tool(&context, code, &["capture-playbook", "write", "--stdin"]);
        assert_eq!(repo.path().join(TARGET).exists(), code == 0);
    }
}

#[test]
fn a_second_writer_waits_and_then_reports_a_conflict() {
    let (repo, context) = repo();
    tool(&context, 0, &["capture-playbook", "write", "--stdin"]);

    let (fs, mock) = Fs::new_mocked();
    let first = Context {
        fs,
        input: payload("Writer one"),
        ..context.clone()
    };
    let (fs, second_mock) = Fs::new_mocked();
    let second = Context {
        fs,
        input: payload("Writer two"),
        ..context
    };
    let (at_lock, reached_lock) = mpsc::channel();
    second_mock.before(FsCall::Flock, move || {
        at_lock.send(()).expect("the first writer waits for this");
        Ok(())
    });
    let (start, started) = mpsc::channel::<()>();
    // The first writer has the lock when it replaces the file. It lets the second one get to the same lock.
    mock.before(FsCall::Replace, move || {
        start.send(()).expect("the second writer waits for this");
        reached_lock
            .recv_timeout(Duration::from_secs(20))
            .expect("the second writer gets to the lock");
        Ok(())
    });
    let second = thread::spawn(move || {
        started.recv().expect("the first writer starts this");
        let args = ["capture-playbook", "write", "--stdin", "--update", "--json"];
        tool(&second, 3, &args).json()
    });
    tool(
        &first,
        0,
        &["capture-playbook", "write", "--stdin", "--update"],
    );
    let conflict = second.join().expect("the second writer ends");

    assert_eq!(conflict["status"], "conflict");
    let text = fs::read_to_string(repo.path().join(TARGET)).expect("the playbook");
    assert!(text.contains("# Writer one"), "{text}");
    assert_eq!(repo.names(".byte-stack/playbooks"), ["release-notes.md"]);
}

#[test]
fn a_file_saved_during_the_write_survives_force() {
    let (repo, context) = repo();
    let target = repo.write(TARGET, "# By hand\n");
    let (fs, mock) = Fs::new_mocked();
    let saved = target.clone();
    mock.before(FsCall::Read, move || {
        fs::write(&saved, "# Saved just now\n")
    });
    let context = Context { fs, ..context };
    let args = ["capture-playbook", "write", "--stdin", "--force"];
    tool(&context, 3, &args);
    assert_eq!(fs::read(&target).expect("the file"), b"# Saved just now\n");
}

#[test]
fn a_target_of_any_kind_that_appears_during_the_write_survives() {
    let args = ["capture-playbook", "write", "--stdin", "--json"];
    let (repo, plain) = repo();
    let target = repo.path().join(TARGET);
    tool(&plain, 0, &args);
    let same = fs::read(&target).expect("the playbook");
    fs::remove_file(&target).expect("removed");

    let late = |make: fn(&Path, &[u8]) -> std::io::Result<()>, code| {
        let (fs, mock) = Fs::new_mocked();
        let (path, same) = (target.clone(), same.clone());
        mock.before(FsCall::Link, move || make(&path, &same));
        let context = Context {
            fs,
            ..plain.clone()
        };
        tool(&context, code, &args)
    };
    let folder = late(|path, _| fs::create_dir(path), 3);
    assert_eq!(folder.json()["status"], "conflict");
    assert!(target.is_dir());
    fs::remove_dir(&target).expect("removed");

    late(|path, _| symlink("elsewhere.md", path), 2);
    assert!(target.is_symlink());
    fs::remove_file(&target).expect("removed");

    let twin = late(|path, same| fs::write(path, same), 0);
    assert_eq!(twin.json()["status"], "unchanged");
    assert_eq!(repo.names(".byte-stack/playbooks"), ["release-notes.md"]);
}
