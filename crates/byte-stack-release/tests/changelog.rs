//! `byte-stack-changelog` as the release script starts it.

use std::ffi::OsStr;
use std::fs::{self, Permissions};
use std::io::Write as _;
use std::os::unix::ffi::OsStrExt as _;
use std::os::unix::fs::PermissionsExt as _;
use std::path::Path;
use std::process::{Command, Output, Stdio};

use serde_json::{Value, json};

#[expect(dead_code, reason = "the tests of byte-stack-core use the rest")]
#[path = "../../byte-stack-core/tests/it/common.rs"]
mod temp;

use temp::Temp;

const CHANGELOG: &str =
    "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Add X. <!-- #1 -->\n- Fix Y. <!-- #2 #3 -->\n";
const FILE: &str = "plugins/byte-stack/README.md";

fn command(folder: &Path, args: &[&str]) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_byte-stack-changelog"));
    command.args(args).current_dir(folder);
    command
}

fn text(bytes: &[u8]) -> &str {
    std::str::from_utf8(bytes).expect("text")
}

fn add(folder: &Temp, pr: &str, version: &str, title: &str) -> Output {
    let args = [
        pr,
        version,
        "--changelog",
        "C.md",
        "--title",
        title,
        "--files",
        FILE,
    ];
    command(folder.path(), &args).output().expect("it starts")
}

fn parse(input: &str) -> Output {
    let mut child = command(Path::new("/"), &["parse"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("it starts");
    let mut stdin = child.stdin.take().expect("a pipe");
    stdin.write_all(input.as_bytes()).expect("it reads");
    drop(stdin);
    child.wait_with_output().expect("it ends")
}

#[test]
fn parse_prints_the_sections_and_refuses_a_broken_changelog() {
    let output = parse(CHANGELOG);
    assert_eq!(output.status.code(), Some(0));
    let found: Value = serde_json::from_slice(&output.stdout).expect("JSON");
    let expected = json!({"sections": [{"version": "1.0.0", "bullets": [
        {"line": "- Add X. <!-- #1 -->", "sentence": "Add X.", "prs": ["1"]},
        {"line": "- Fix Y. <!-- #2 #3 -->", "sentence": "Fix Y.", "prs": ["2", "3"]},
    ]}]});
    assert_eq!(found, expected);

    let output = parse(&CHANGELOG.replace("Add X.", "See https://secret.invalid."));
    assert_eq!(output.status.code(), Some(2));
    assert_eq!(text(&output.stdout), "");
    assert_eq!(
        text(&output.stderr),
        "update_changelog: existing changelog bullet must be one plain sentence with no links\n"
    );
}

#[test]
fn a_pull_request_is_added_once_and_the_file_keeps_its_mode() {
    let folder = Temp::new();
    let path = folder.write("C.md", CHANGELOG);
    fs::set_permissions(&path, Permissions::from_mode(0o640)).expect("a mode");
    let output = add(&folder, "4", "1.1.0", "feat(x): add z (#4)");
    assert_eq!(text(&output.stdout), "Added PR #4 to version 1.1.0.\n");
    let new = "Intro.\n\n## 1.1.0\n\n- Add z. <!-- #4 -->\n";
    let expected = CHANGELOG.replace("Intro.\n", new);
    assert_eq!(fs::read_to_string(&path).expect("the file"), expected);
    let mode = fs::metadata(&path).expect("the file").permissions().mode();
    assert_eq!(mode & 0o777, 0o640);

    for pr in ["4", "3"] {
        let output = add(&folder, pr, "1.2.0", "fix: again");
        let expected = format!("Unchanged: PR #{pr} is already recorded.\n");
        assert_eq!(text(&output.stdout), expected);
    }
    assert_eq!(fs::read_to_string(&path).expect("the file"), expected);
}

#[test]
fn the_default_changelog_is_the_one_of_the_checkout() {
    let repo = Temp::new();
    let path = repo.write("plugins/byte-stack/CHANGELOG.md", CHANGELOG);
    repo.commit_all();
    let args = ["4", "1.0.0", "--title=fix: z", "--files", FILE];
    let folder = repo.path().join("plugins");
    let output = command(&folder, &args).output().expect("it starts");
    assert_eq!(output.status.code(), Some(0));
    let changed = fs::read_to_string(path).expect("the file");
    assert!(changed.contains("- Z. <!-- #4 -->\n- Add X."), "{changed}");
}

#[test]
fn a_refused_title_or_path_is_not_printed() {
    let secret = "SECRET-7f3a";
    let folder = Temp::new();
    for title in [
        format!("feat: {secret}\u{1b}[31m"),
        format!("feat: https://{secret}.invalid"),
        format!("feat: {secret} <!-- #9 -->"),
        format!("feat: {secret}. Two"),
    ] {
        let output = add(&folder, "4", "1.0.0", &title);
        assert_eq!(output.status.code(), Some(2), "{title:?}");
        assert!(!text(&output.stderr).contains(secret), "{title:?}");
        assert!(!folder.path().join("C.md").exists());
    }
    let path = format!("{secret}/C.md");
    let args = [
        "4",
        "1.0.0",
        "--changelog",
        &path,
        "--title=x",
        "--files",
        FILE,
    ];
    let output = command(folder.path(), &args).output().expect("it starts");
    assert_eq!(
        text(&output.stderr),
        "update_changelog: could not write --changelog\n"
    );
    assert!(!folder.path().join(secret).exists());
}

#[test]
fn a_joined_value_keeps_its_bytes() {
    let folder = Temp::new();
    let run = |title: &[u8], file: &[u8]| {
        let joined = [title, file].map(OsStr::from_bytes);
        let mut command = command(folder.path(), &["4", "1.0.0", "--changelog", "C.md"]);
        command.args(joined).output().expect("it starts")
    };
    let output = run(
        b"--title=fix: a=b",
        b"--files=plugins/byte-stack/old-\xe9.md",
    );
    assert_eq!(text(&output.stdout), "Added PR #4 to version 1.0.0.\n");
    let written = fs::read_to_string(folder.path().join("C.md")).expect("the file");
    assert!(written.contains("- A=b. <!-- #4 -->"), "{written}");

    let title = "update_changelog: PR title must be a single line of plain text\n";
    let arguments = "update_changelog: invalid or missing arguments. Run with --help for usage.\n";
    for (hostile, expected) in [
        (b"--title=SECRET-7f3a \xff".as_slice(), title),
        (b"--SECRET-7f3a\xff=x", arguments),
        (b"--title\xff=SECRET-7f3a", arguments),
        (b"--=SECRET-7f3a", arguments),
    ] {
        let output = run(hostile, b"--files=plugins/byte-stack/README.md");
        assert_eq!(output.status.code(), Some(2));
        assert_eq!(text(&output.stderr), expected);
    }
}

#[test]
fn parse_refuses_an_input_that_it_would_have_to_cut() {
    // The limit falls on the end of a line, so the part before it is a whole changelog.
    let limit = byte_stack_core::proc::MAX_OUTPUT;
    // One long line fills it, because many short ones make the test slow.
    let filler = "x".repeat(limit - CHANGELOG.len());
    let mut input = CHANGELOG.replace("Intro.", &format!("Intro.{filler}"));
    assert_eq!(parse(&input).status.code(), Some(0));
    input.push_str("\n## 0.9.0\n\n- Add old. <!-- #9 -->\n");
    let output = parse(&input);
    assert_eq!(output.status.code(), Some(2));
    assert_eq!(text(&output.stdout), "");
    assert_eq!(
        text(&output.stderr),
        "update_changelog: could not read --changelog\n"
    );
}
