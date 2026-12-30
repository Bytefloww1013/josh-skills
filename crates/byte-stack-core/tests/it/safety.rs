//! What may leave a tool: no secret, no home path and no text that nobody chose.

use std::io::{self, ErrorKind, Write};
use std::path::Path;

use byte_stack_core::safety::{
    Emit, FixedError, SafeLabel, Sanitizer, has_local_path, has_secret, redact_local_paths,
};
use serde_json::json;

use crate::common::is_fast;

// Joined here so that no scanner takes this file for a leak.
const HOME: &str = concat!("/ho", "me/someone");
const MAC: &str = concat!("/Us", "ers/someone");
const WINDOWS: &str = concat!("C:\\Us", "ers\\someone\\notes.txt");

fn secrets() -> [String; 5] {
    let long = "A1b2C3d4E5f6G7h8I9j0";
    [
        format!("ghp{}{long}", '_'),
        format!("github{}{long}", "_pat_"),
        format!("sk{}{long}", '-'),
        format!("AKIA{}", "ABCDEFGHIJKLMNOP"),
        format!("-----BEGIN {} KEY-----", "RSA PRIVATE"),
    ]
}

#[test]
fn a_label_holds_only_a_short_safe_name() {
    for good in ["git", "src/a-b_c.rs", "v1.2"] {
        assert_eq!(SafeLabel::new(good).expect(good).as_str(), good);
    }
    let long = "a".repeat(SafeLabel::MAX_LEN + 1);
    for bad in ["", "a b", "a\nb", "$(x)", "é", "a`b", &long] {
        assert_eq!(SafeLabel::new(bad), None, "{bad}");
    }
}

#[test]
fn an_os_error_says_why_and_never_where() {
    let missing = std::fs::read("/SYNTHETICMARKERQX").unwrap_err();
    assert_eq!(
        FixedError::from_io(&missing).message(),
        "No such file or directory"
    );
    let custom = io::Error::other("SYNTHETICMARKERQX");
    assert_eq!(FixedError::from_io(&custom).message(), "os error");
}

#[test]
fn secrets_are_found_and_look_alikes_are_not() {
    for secret in secrets() {
        assert!(has_secret(&format!("token {secret} end")), "{secret}");
    }
    for plain in [
        "ghp_short",
        "risk-assessment-of-the-whole-thing",
        "AKIA123",
        "-----BEGIN PUBLIC KEY-----",
    ] {
        assert!(!has_secret(plain), "{plain}");
    }
}

#[test]
fn home_paths_are_found_and_look_alikes_are_not() {
    for text in [
        format!("see {HOME}/x"),
        format!("see {MAC}/x"),
        WINDOWS.to_owned(),
        format!("file://{HOME}/x"),
        format!("-I{HOME}/include"),
        format!("/mnt/disk{HOME}/x"),
    ] {
        assert!(has_local_path(&text, true), "{text}");
        assert!(has_local_path(&text, false), "{text}");
    }
    let relative = format!("docs{HOME}/x");
    assert!(has_local_path(&relative, false));
    assert!(!has_local_path(&relative, true));
    for plain in [
        format!("https://example.com{HOME}/x"),
        "/home".to_owned(),
        "/srv/homes/x".to_owned(),
    ] {
        assert!(!has_local_path(&plain, false), "{plain}");
        assert_eq!(redact_local_paths(&plain), plain);
    }
}

#[test]
fn a_scheme_starts_at_the_first_letter_of_its_word() {
    for (text, kept) in [
        (format!("1+ssh://host{HOME}/x"), "1+<local-path>"),
        (format!("--I{HOME}/x"), "-<local-path>"),
        (format!("git+ssh://h{HOME}/x, b"), "<local-path>, b"),
    ] {
        assert_eq!(redact_local_paths(&text), kept);
    }
}

#[test]
fn a_web_url_does_not_hide_the_path_beside_it() {
    let url = format!("https://example.com{HOME}/page");
    let text = format!("{url} and {HOME}/secret.txt");
    assert_eq!(redact_local_paths(&text), format!("{url} and <local-path>"));
}

#[test]
fn known_folders_become_tokens_and_their_neighbours_stay() {
    let repo = Path::new("/srv/work/repo");
    let clean = Sanitizer::new(
        Some(repo),
        Some(&repo.join("bmode")),
        &[Path::new("/srv/work")],
    );
    assert_eq!(clean.clean("/srv/work/repo/bmode/x.md"), "<bmode>/x.md");
    assert_eq!(clean.clean("/srv/work/repo/a"), "<repo>/a");
    assert_eq!(clean.clean("in /srv/work."), "in <cwd>.");
    assert_eq!(clean.clean("/srv/work/repo-old/a"), "<cwd>/repo-old/a");
    assert_eq!(clean.clean("/srv/workshop"), "/srv/workshop");
    assert!(clean.is_sensitive("/srv/work/repo"));
    assert!(!clean.is_sensitive("/srv/workshop"));
}

#[test]
fn clean_output_is_not_sensitive() {
    let clean = Sanitizer::new(Some(Path::new(HOME)), None, &[]);
    for text in secrets()
        .into_iter()
        .chain([format!("{HOME}/a {MAC}/b"), WINDOWS.to_owned()])
    {
        let out = clean.clean(&text);
        assert!(!clean.is_sensitive(&out), "{out}");
        assert_eq!(clean.clean(&out), out);
    }
}

#[test]
fn a_diff_keeps_its_shape_and_loses_the_key() {
    let clean = Sanitizer::new(None, None, &[]);
    let begin = format!("-----BEGIN {} KEY-----", "RSA PRIVATE");
    let end = format!("-----END {} KEY-----", "RSA PRIVATE");
    let diff =
        format!("@@ -1 +1,5 @@\n keep\n+{begin}\n+bm90IGEga2V5\n+{end}\n+after\n-{HOME}/x\n");
    let out = clean.redact_diff(&diff);
    assert_eq!(out.lines().count(), diff.lines().count());
    assert!(
        !out.contains("bm90IGEga2V5") && !out.contains("someone"),
        "{out}"
    );
    assert!(out.starts_with("@@ -1 +1,5 @@\n keep\n+"), "{out}");
    assert!(out.contains("\n+after\n-"), "{out}");
}

#[test]
fn a_printed_value_is_clean_in_every_form() {
    let clean = Sanitizer::new(None, None, &[]);
    let path = format!("{HOME}/x");
    let value = json!({"b": [path, 1, null], path.as_str(): true, "a": {"diff": format!("+{path}\n ok\n")}});
    for form in [Emit::Text, Emit::Json, Emit::CompactJson] {
        let mut out = Vec::new();
        clean.emit(&mut out, &value, form).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(
            !text.contains("someone") && text.contains(" ok"),
            "{form:?}: {text}"
        );
    }
    let mut out = Vec::new();
    clean
        .emit(&mut out, &json!({"b": 1, "a": [2]}), Emit::CompactJson)
        .unwrap();
    assert_eq!(
        String::from_utf8(out).unwrap().trim_end(),
        r#"{"a":[2],"b":1}"#
    );
}

#[test]
fn a_closed_pipe_is_reported() {
    struct Closed;
    impl Write for Closed {
        fn write(&mut self, _: &[u8]) -> io::Result<usize> {
            Err(ErrorKind::BrokenPipe.into())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    let clean = Sanitizer::new(None, None, &[]);
    let error = clean.emit(Closed, &json!("x"), Emit::Text).unwrap_err();
    assert_eq!(error.kind(), ErrorKind::BrokenPipe);
}

#[test]
fn long_lines_take_linear_time() {
    let clean = Sanitizer::new(Some(Path::new("/srv/repo")), None, &[]);
    for piece in [
        "a",
        "a1",
        "1",
        "+-",
        "a-",
        "a.",
        "https://aaaa.",
        "/",
        "/home",
        "https://a-",
        "http://[::",
        "-----BEGIN A",
        "x/home/y",
        "C:\\Users\\",
    ] {
        let text = piece.repeat(200_000 / piece.len());
        is_fast(piece, || clean.clean(&text));
    }
}
