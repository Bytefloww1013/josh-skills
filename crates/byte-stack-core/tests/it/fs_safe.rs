//! Writes that never lose a file, and reads that never block.

use std::fs;
use std::os::unix::fs::{PermissionsExt as _, symlink};
use std::path::Path;
use std::process::Command;

use byte_stack_core::fs_safe::{
    AssetError, AssetWrite, Fs, FsCall, check_regular, checked, is_under, read_bounded,
    resolve_lenient, sha256_file, sha256_hex, write_asset, write_json_atomic,
};
use byte_stack_core::safety::FixedError;
use serde_json::json;

use crate::common::Temp;

const NO_LINK: i32 = 1; // EPERM, what a file system without hard links answers
const IO: i32 = 5; // EIO

fn write(content: &'static str, expected: Option<&'static str>) -> AssetWrite<'static> {
    AssetWrite {
        content: content.as_bytes(),
        expected: expected.map(str::as_bytes),
        executable: false,
    }
}

fn put(fs: &Fs, repo: &Temp, write: AssetWrite<'_>) -> Result<(), AssetError> {
    write_asset(fs, repo.path(), &["a", "b.md"], write, |_| Ok(())).map(|_| ())
}

fn mode(path: &Path) -> u32 {
    fs::metadata(path).expect("metadata").permissions().mode() & 0o7777
}

#[test]
fn a_write_creates_updates_and_leaves_nothing_else() {
    let repo = Temp::new();
    let fs = Fs::native();
    put(&fs, &repo, write("one", None)).expect("created");
    put(&fs, &repo, write("two", Some("one"))).expect("updated");
    assert_eq!(
        fs::read_to_string(repo.path().join("a/b.md")).unwrap(),
        "two"
    );
    assert_eq!(repo.names("a"), ["b.md"]);
}

#[test]
fn a_target_that_changed_keeps_its_content() {
    let repo = Temp::new();
    let target = repo.write("a/b.md", "theirs");
    for expected in [None, Some("mine")] {
        let error = put(&Fs::native(), &repo, write("new", expected)).unwrap_err();
        assert!(error.is_changed(), "{error}");
        assert_eq!(error.current(), Some(&b"theirs"[..]));
        assert_eq!(fs::read(&target).unwrap(), b"theirs");
    }
    fs::remove_file(&target).unwrap();
    let error = put(&Fs::native(), &repo, write("new", Some("mine"))).unwrap_err();
    assert!(error.is_changed() && error.current().is_none(), "{error}");
    assert_eq!(repo.names("a"), Vec::<String>::new());
}

#[test]
fn a_file_saved_between_the_check_and_the_replacement_survives() {
    let repo = Temp::new();
    let target = repo.write("a/b.md", "old");
    let (fs, mock) = Fs::new_mocked();
    let saved = target.clone();
    // The last read of the target sees the save that came just before it.
    mock.before(FsCall::Read, move || fs::write(&saved, "saved"));
    let error = put(&fs, &repo, write("new", Some("old"))).unwrap_err();
    assert_eq!(error.current(), Some(&b"saved"[..]));
    assert_eq!(fs::read(&target).unwrap(), b"saved");
    assert_eq!(repo.names("a"), ["b.md"]);
}

#[test]
fn a_file_that_appears_while_a_new_one_is_written_survives() {
    for link_works in [true, false] {
        let repo = Temp::new();
        let target = repo.path().join("a/b.md");
        let (fs, mock) = Fs::new_mocked();
        let appears = target.clone();
        if link_works {
            mock.before(FsCall::Link, move || fs::write(&appears, "theirs"));
        } else {
            mock.fail(FsCall::Link, NO_LINK);
            mock.before(FsCall::Open, move || fs::write(&appears, "theirs"));
        }
        let error = put(&fs, &repo, write("new", None)).unwrap_err();
        assert!(error.is_changed(), "{error}");
        assert_eq!(fs::read(&target).unwrap(), b"theirs");
        assert_eq!(repo.names("a"), ["b.md"]);
    }
}

#[test]
fn a_file_system_without_hard_links_still_gets_the_file() {
    let repo = Temp::new();
    let (fs, mock) = Fs::new_mocked();
    mock.fail(FsCall::Link, NO_LINK);
    put(&fs, &repo, write("new", None)).expect("created");
    assert_eq!(fs::read(repo.path().join("a/b.md")).unwrap(), b"new");
    assert_eq!(repo.names("a"), ["b.md"]);
}

#[test]
fn without_hard_links_a_file_that_took_the_claimed_name_survives() {
    let repo = Temp::new();
    let target = repo.path().join("a/b.md");
    let (fs, mock) = Fs::new_mocked();
    mock.fail(FsCall::Link, NO_LINK);
    let taken = target.clone();
    mock.before(FsCall::Pin, move || {
        fs::remove_file(&taken)?;
        fs::write(&taken, "theirs")
    });
    put(&fs, &repo, write("new", None)).unwrap_err();
    assert_eq!(fs::read(&target).unwrap(), b"theirs");
}

#[test]
fn a_failed_call_leaves_the_old_file_and_no_staged_file() {
    for call in [FsCall::Stage, FsCall::Close, FsCall::Replace] {
        let repo = Temp::new();
        let target = repo.write("a/b.md", "old");
        let (fs, mock) = Fs::new_mocked();
        mock.fail(call, IO);
        let error = put(&fs, &repo, write("new", Some("old"))).unwrap_err();
        assert!(error.is_io(), "{call:?}: {error}");
        assert_eq!(fs::read(&target).unwrap(), b"old", "{call:?}");
        assert_eq!(repo.names("a"), ["b.md"], "{call:?}");
    }
}

#[test]
fn a_failed_check_stops_the_write_and_sees_the_suffix() {
    let repo = Temp::new();
    let refused = write_asset(
        &Fs::native(),
        repo.path(),
        &["b.md"],
        write("new", None),
        |staged| {
            assert_eq!(staged.extension().unwrap(), "md");
            assert_eq!(fs::read(staged).unwrap(), b"new");
            Err(AssetError::invalid(FixedError::new("refused"), None))
        },
    );
    assert_eq!(refused.unwrap_err().reason().message(), "refused");
    assert_eq!(repo.names(""), Vec::<String>::new());
}

#[test]
fn a_file_keeps_its_mode_and_gains_only_execute_bits() {
    let repo = Temp::new();
    let target = repo.write("a/b.md", "old");
    fs::set_permissions(&target, fs::Permissions::from_mode(0o640)).unwrap();
    put(&Fs::native(), &repo, write("new", Some("old"))).unwrap();
    assert_eq!(mode(&target), 0o640);
    let run = AssetWrite {
        executable: true,
        ..write("run", Some("new"))
    };
    put(&Fs::native(), &repo, run).unwrap();
    assert_eq!(mode(&target) & 0o700, 0o700);
    assert_eq!(mode(&target) & 0o022, 0, "no new write bits");
}

#[test]
fn symlinks_and_odd_parts_are_refused() {
    let repo = Temp::new();
    let outside = Temp::new();
    symlink(outside.path(), repo.path().join("link")).unwrap();
    symlink(outside.path().join("absent"), repo.path().join("dangling")).unwrap();
    repo.write("file", "x");
    let base = repo.path();
    for parts in [
        &["link"][..],
        &["link", "x"],
        &["dangling"],
        &["file", "x"],
        &[".."],
        &["."],
        &[""],
        &["a/b"],
        &["/etc"],
        &["a", "..", "b"],
    ] {
        checked(base, parts).unwrap_err();
        write_asset(&Fs::native(), base, parts, write("new", None), |_| Ok(())).unwrap_err();
    }
    assert_eq!(checked(base, &["a", "b"]).unwrap(), base.join("a/b"));
    assert_eq!(outside.names(""), Vec::<String>::new());
}

#[test]
fn a_named_pipe_is_refused_without_blocking() {
    let folder = Temp::new();
    let pipe = folder.path().join("pipe");
    assert!(
        Command::new("mkfifo")
            .arg(&pipe)
            .status()
            .unwrap()
            .success()
    );
    check_regular(&pipe).unwrap_err();
    sha256_file(&pipe).unwrap_err();
    read_bounded(&pipe, 10).unwrap_err();
    check_regular(&folder.path().join("absent")).unwrap();
}

#[test]
fn hashes_and_bounded_reads() {
    let folder = Temp::new();
    // The digest of "abc" from FIPS 180-2.
    let abc = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
    let file = folder.write("abc", "abc");
    assert_eq!(sha256_hex(b"abc"), abc);
    assert_eq!(sha256_file(&file).unwrap(), abc);
    assert_eq!(read_bounded(&file, 2).unwrap(), (b"ab".to_vec(), true));
    assert_eq!(read_bounded(&file, 3).unwrap(), (b"abc".to_vec(), false));
    assert_eq!(
        read_bounded(&file, u64::MAX).unwrap(),
        (b"abc".to_vec(), false)
    );
    assert!(
        sha256_file(&folder.path().join("no"))
            .unwrap_err()
            .is_not_found()
    );
}

#[test]
fn json_is_replaced_in_one_step() {
    let folder = Temp::new();
    let path = folder.path().join("deep/state.json");
    write_json_atomic(&path, &json!({"b": 1, "a": "é"})).unwrap();
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        "{\n  \"a\": \"\\u00e9\",\n  \"b\": 1\n}\n"
    );
    assert_eq!(folder.names("deep"), ["state.json"]);
    let link = folder.path().join("link.json");
    symlink(&path, &link).unwrap();
    write_json_atomic(&link, &json!({})).unwrap_err();
    assert!(fs::read_to_string(&path).unwrap().contains("\"b\": 1"));
}

#[test]
fn paths_resolve_past_their_end() {
    let folder = Temp::new();
    fs::create_dir(folder.path().join("real")).unwrap();
    symlink("real", folder.path().join("link")).unwrap();
    let link = folder.path().join("link");
    assert_eq!(
        resolve_lenient(&link.join("x/../y")),
        folder.path().join("real/y")
    );
    assert!(is_under(&link.join("new"), &folder.path().join("real")));
    // A neighbour whose name only starts the same is not below.
    assert!(!is_under(
        &folder.path().join("real-2/x"),
        &folder.path().join("real")
    ));
    symlink("loop", folder.path().join("loop")).unwrap();
    let _ = resolve_lenient(&folder.path().join("loop/x"));
}

#[test]
fn an_error_shows_no_path_and_no_content() {
    let folder = Temp::new();
    let error = sha256_file(&folder.path().join("SYNTHETICMARKERQX")).unwrap_err();
    assert!(!error.to_string().contains("SYNTHETICMARKERQX"), "{error}");
    assert!(error.path().is_some());
}
