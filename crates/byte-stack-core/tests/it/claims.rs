//! The facts in a post, the claims that cover them, and the checks that may run.

use std::collections::BTreeSet;
use std::fs;
use std::path::PathBuf;
use std::time::Duration;

use byte_stack_core::claims::{
    CheckInput, CheckResult, ClaimsChecker, FactKind, PassedChecks, Post, facts, judgements,
};
use byte_stack_core::proc::{EnvMap, Runner, RunnerMock};
use serde_json::{Value, json};

use crate::common::{self, Temp, git};
use crate::cpu::is_fast;

const MARKER: &str = "SYNTHETICMARKERQX";
const CARGO: &str = r#"[package]
name = "cache"
version = "0.4.0"
rust-version = "1.80"

[dependencies]
serde = "1.0.210"
rusqlite = "0.32.1"
"#;
const DB: &str = "use rusqlite::Connection;\n\npub fn open() -> Connection {\n    let pool = Pool::new();\n    pool.get()\n}\n";
const TITLE: &str = "[FEATURE] Upgrade rusqlite to 0.33.0 in the cache crate";
const BODY: &str = "## Why

The cache crate pins serde 1.0.210 and rusqlite 0.32.1, and its MSRV is 1.80.
PR #12 moved the pool setup to src/db.rs:4.

## Requirements

- Upgrade rusqlite to 0.33.0.
";
const CLAIMS: &str = r#"CLAIM serde 1.0.210 || CHECK git grep -q -F 'serde = "1.0.210"' -- Cargo.toml
CLAIM rusqlite 0.32.1 || CHECK git grep -q -F 'rusqlite = "0.32.1"' -- Cargo.toml
CLAIM MSRV 1.80 || CHECK git grep -q -F 'rust-version = "1.80"' -- Cargo.toml
CLAIM PR #12 moved the pool setup || CHECK git grep -q -F "pool setup (#12)" -- CHANGELOG.md
QUOTE src/db.rs:4 || TEXT let pool = Pool::new();
PROPOSED 0.33.0
"#;

fn repo() -> Temp {
    let repo = Temp::new();
    repo.write("Cargo.toml", CARGO);
    repo.write("src/db.rs", DB);
    repo.write("CHANGELOG.md", "- Move the pool setup (#12)\n");
    repo.write("Makefile", "all:\n\tcargo build\n");
    repo.write("data.json", "{\"a\": 1}\n");
    repo.commit_all();
    repo
}

fn checker(extra: &[(&str, &str)]) -> ClaimsChecker {
    let mut env = common::env();
    env.remove("CLAIMS_CHECK_TIMEOUT".as_ref() as &std::ffi::OsStr);
    env.extend(
        extra
            .iter()
            .map(|&(name, value)| (name.into(), value.into())),
    );
    ClaimsChecker::new(Runner::native(), &env)
}

fn input<'a>(title: &'a str, body: &'a str, claims: &'a str) -> CheckInput<'a> {
    CheckInput {
        post: Post { title, body },
        claims,
        verdicts: None,
        files: &[],
    }
}

fn check(repo: &Temp, title: &str, body: &str, claims: &str) -> CheckResult {
    checker(&[]).check(input(title, body, claims), repo.path())
}

fn shown(text: &str, kinds: &[FactKind]) -> Vec<(&'static str, String)> {
    facts(text, kinds, &BTreeSet::new())
        .into_iter()
        .map(|fact| (fact.kind.as_str(), fact.text))
        .collect()
}

fn versions(text: &str) -> Vec<String> {
    shown(text, &[FactKind::Version])
        .into_iter()
        .map(|(_, text)| text)
        .collect()
}

fn on_path(tool: &str) -> bool {
    let found = ["/usr/local/bin", "/usr/bin", "/bin"]
        .iter()
        .any(|dir| PathBuf::from(dir).join(tool).is_file());
    if !found {
        eprintln!("not run: {tool} is not on the system PATH");
    }
    found
}

#[test]
fn complete_claims_pass() {
    let repo = repo();
    let result = check(&repo, TITLE, BODY, CLAIMS);
    assert!(result.is_ok(), "{:?}", result.describe(9));
    assert_eq!(result.to_json()["ok"], json!(true));
}

#[test]
fn a_false_check_and_a_moved_quote_name_their_line() {
    let repo = repo();
    let result = check(
        &repo,
        TITLE,
        BODY,
        &CLAIMS.replace("'serde = \"1.0.210\"'", "'serde = \"1.0.211\"'"),
    );
    assert_eq!(
        result.describe(9),
        ["claims line 1: CHECK (git grep) did not pass: exit 1"]
    );
    let result = check(
        &repo,
        TITLE,
        &BODY.replace("db.rs:4", "db.rs:5"),
        &CLAIMS.replace("db.rs:4", "db.rs:5"),
    );
    assert_eq!(
        result.describe(9),
        ["claims line 5: QUOTE did not pass: the text is not at the cited line"]
    );
}

#[test]
fn a_quote_can_not_leave_the_checkout() {
    let repo = repo();
    let outside = Temp::new();
    outside.write("x.md", "anything\n");
    std::os::unix::fs::symlink(outside.path(), repo.path().join("out")).unwrap();
    for place in ["../x.md:1", "out/x.md:1", "/etc/passwd:1"] {
        let result = check(
            &repo,
            "",
            &format!("see {place}\n"),
            &format!("QUOTE {place} || TEXT anything\n"),
        );
        assert!(!result.is_ok(), "{place}");
    }
}

#[test]
fn every_fact_needs_its_own_claim() {
    let repo = repo();
    for (token, line) in [
        ("1.0.210", "CLAIM serde"),
        ("#12", "CLAIM PR"),
        ("src/db.rs:4", "QUOTE"),
        ("0.33.0", "PROPOSED"),
    ] {
        let kept: String = CLAIMS
            .lines()
            .filter(|text| !text.starts_with(line))
            .flat_map(|text| [text, "\n"])
            .collect();
        let result = check(&repo, TITLE, BODY, &kept);
        let found: BTreeSet<&str> = result
            .uncovered
            .iter()
            .map(|fact| fact.text.as_str())
            .collect();
        assert_eq!(found, BTreeSet::from([token]));
    }
    // A fact in the title counts too.
    let result = check(&repo, TITLE, "No facts.\n", "NO CLAIMS\n");
    assert_eq!(result.uncovered.len(), 1);
}

#[test]
fn a_near_miss_covers_nothing() {
    let repo = repo();
    for (body, claim) in [
        (
            "serde 1.0.21",
            "CLAIM serde 1.0.210 || CHECK git rev-parse --verify HEAD",
        ),
        ("see src/db.rs:4", "QUOTE src/db.rs:42 || TEXT x"),
        (
            "fixed by #1",
            "CLAIM PR #12 || CHECK git rev-parse --verify HEAD",
        ),
        (
            "see other/repo#5",
            "CLAIM other/repo#55 || CHECK git rev-parse --verify HEAD",
        ),
    ] {
        assert_eq!(check(&repo, "", body, claim).uncovered.len(), 1, "{body}");
    }
}

#[test]
fn an_empty_or_mixed_claims_file_fails() {
    let repo = repo();
    assert!(check(&repo, "Follow-up", "Thanks, merged.\n", "NO CLAIMS\n").is_ok());
    for (body, claims) in [
        ("Fixed in 1.2.3.\n", "NO CLAIMS\n"),
        ("x\n", "NO CLAIMS\nPROPOSED 1.2\n"),
        ("Plain note.\n", ""),
        ("Plain note.\n", "  \n\n"),
        ("x\n", "CLAIM serde is fine\n"),
        ("x\n", "SURELY true\n"),
    ] {
        assert!(!check(&repo, "", body, claims).is_ok(), "{claims:?}");
    }
}

#[test]
fn versions_are_told_from_measurements() {
    // The cases that tests/test_byte_stack_claims.py states.
    let cases: Vec<(String, Vec<String>)> =
        serde_json::from_str::<Vec<Value>>(include_str!("data/claims-versions.json"))
            .expect("the table")
            .iter()
            .map(|case| {
                let expected = case[1].as_array().expect("a list");
                let text = |value: &Value| value.as_str().expect("text").to_owned();
                (text(&case[0]), expected.iter().map(text).collect())
            })
            .collect();
    assert!(cases.len() > 200);
    let wrong: Vec<_> = cases
        .iter()
        .filter(|(text, expected)| versions(text) != *expected)
        .collect();
    assert_eq!(wrong, Vec::<&(String, Vec<String>)>::new());
    for unit in [
        "%", "s", "ms", "us", "µs", "μs", "ns", "KiB", "MiB", "GiB", "KB", "MB", "GB", "x", "×",
    ] {
        for space in ["", " "] {
            assert_eq!(
                versions(&format!("12.5{space}{unit}, 0.87{space}{unit}")),
                Vec::<String>::new()
            );
        }
        assert_eq!(versions(&format!("1.5 {unit}2")), ["1.5"]);
    }
    assert_eq!(versions("1.2-rcms..٢s"), ["1.2-rcm"]);
}

#[test]
fn facts_have_a_kind_and_look_alikes_have_none() {
    let text = "On 2026-12-04 at localhost:8080, example.com:443 and 10.0.0.1:5432, comment 7424761427 said deadbeef.";
    assert_eq!(shown(text, &FactKind::FILE), []);
    let text = "commit 8ae0bf3, RUSTSEC-2024-0001, CVE-2024-12345, GHSA-abcd-efgh-ijkl, v2.4.3, README.md:3 and \
                https://example.com/a/1.2.3#L5 and #7";
    let kinds: Vec<&str> = shown(text, &FactKind::FILE)
        .into_iter()
        .map(|(kind, _)| kind)
        .collect();
    assert_eq!(
        kinds,
        [
            "url",
            "path:line",
            "advisory",
            "advisory",
            "advisory",
            "version",
            "sha",
            "#N"
        ]
    );
    assert_eq!(shown("see #7", &FactKind::INLINE), []);
    let refs = shown("see other/repo#12 and #3", &FactKind::FILE);
    assert_eq!(
        refs,
        [("#N", "other/repo#12".to_owned()), ("#N", "#3".to_owned())]
    );
}

#[test]
fn a_refused_check_runs_nothing() {
    let repo = repo();
    for command in [
        "touch made.txt",
        "/usr/bin/git grep -q x",
        "git -c core.pager=touch grep -q x",
        "sh -c true",
        "git commit -m x",
        "gh pr create --fill",
        "curl -fsS https://example.com",
        "git grep -O touch x",
        "git grep --open-files-in-pager=touch x",
        "git grep -qO x",
        "git grep --out=made.txt x",
        "git grep --textconv x",
        "rg --pre touch x",
        "rg -qz x",
        "rg --hostname-bin=touch x",
        "gh api -X POST repos/a/b/issues",
        "gh api --method=PATCH repos/a/b",
        "gh api -XPOST repos/a/b",
        "gh api -f title=x repos/a/b/issues",
        "gh api --input made.txt repos/a/b",
        "gh api graphql",
        "gh api /graphql",
        "gh api https://example.com/x",
        "gh api --hostname example.com repos/a/b",
        "gh pr view 1 --web",
        "gh issue view 1 -R example.com/a/b",
        "jq -f prog.jq data.json",
        "jq --rawfile x made.txt . data.json",
        "git grep -q x | tee made.txt",
        "git grep -q x > made.txt",
        "git grep -q $(touch made.txt)",
    ] {
        let (runner, calls) = Runner::new_mocked();
        for _ in 0..3 {
            calls.output(0, "", "");
        }
        let claims =
            format!("CLAIM a || CHECK git rev-parse --verify HEAD\nCLAIM b || CHECK {command}\n");
        let result =
            ClaimsChecker::new(runner, &EnvMap::new()).check(input("", "x", &claims), repo.path());
        assert!(!result.is_ok(), "{command}");
        // The checker's own call lists the tracked files. No CHECK ran.
        assert_eq!(calls.calls().len(), 1, "{command}");
        assert!(!format!("{result:?}").contains("made.txt"), "{command}");
    }
}

#[test]
fn an_allowed_check_runs_and_its_exit_counts() {
    let repo = repo();
    git(
        repo.path(),
        &["commit", "-q", "--allow-empty", "-m", "second"],
    );
    for (command, passes) in [
        ("git grep -qF 'serde = \"9.9.9\"' -- Cargo.toml", false),
        ("git merge-base --is-ancestor HEAD~1 HEAD", true),
        ("git merge-base --is-ancestor HEAD HEAD~1", false),
        ("git cat-file -e HEAD:Makefile", true),
        ("git cat-file -e HEAD:missing.txt", false),
        ("git ls-files --error-unmatch src/db.rs", true),
        ("rg -q -F 'rusqlite = \"0.32.1\"' Cargo.toml", true),
        ("rg -q -F 'rusqlite = \"0.0.1\"' Cargo.toml", false),
        ("jq -e '.a == 1' data.json", true),
        ("jq -e '.a == 2' data.json", false),
        ("jq -e 'env.CLAIMS_PROBE_VALUE == null' data.json", true),
    ] {
        if !on_path(command.split(' ').next().unwrap()) {
            continue;
        }
        let checker = checker(&[
            ("CLAIMS_PROBE_VALUE", MARKER),
            ("RIPGREP_CONFIG_PATH", "/dev/null"),
        ]);
        let result = checker.check(
            input("", "x", &format!("CLAIM x || CHECK {command}\n")),
            repo.path(),
        );
        assert_eq!(
            result.is_ok(),
            passes,
            "{command}: {:?}",
            result.describe(9)
        );
    }
}

#[test]
fn a_repository_can_not_start_a_program() {
    let repo = repo();
    let marker = repo.path().join(".git/ran");
    git(
        repo.path(),
        &[
            "config",
            "core.fsmonitor",
            &format!("touch '{}'", marker.display()),
        ],
    );
    let checker = checker(&[]);
    assert_eq!(checker.repo_root(&repo.path().join("src")), repo.path());
    assert!(checker.place_names(repo.path()).contains("Makefile"));
    assert!(
        checker
            .check(
                input("", "x", "CLAIM x || CHECK git rev-parse --verify HEAD\n"),
                repo.path()
            )
            .is_ok()
    );
    assert!(!marker.exists());
}

#[test]
fn a_slow_check_and_a_spent_budget_fail() {
    let repo = repo();
    let line = "CLAIM slow || CHECK git rev-parse --verify HEAD\n";
    let (runner, calls) = Runner::new_mocked();
    calls.output(0, "", "");
    calls.timeout();
    let result =
        ClaimsChecker::new(runner, &EnvMap::new()).check(input("", "x", line), repo.path());
    assert!(
        result.describe(9).join("").contains("timed out"),
        "{:?}",
        result.describe(9)
    );
    let result = checker(&[])
        .with_budget(Duration::ZERO)
        .check(input("", "x", line), repo.path());
    assert!(
        result.describe(9).join("").contains("budget"),
        "{:?}",
        result.describe(9)
    );
    // A setting that is no number means the default.
    assert!(
        checker(&[("CLAIMS_CHECK_TIMEOUT", "soon")])
            .check(input("", "x", line), repo.path())
            .is_ok()
    );
}

#[test]
fn a_judgement_needs_a_verdict_for_this_text() {
    let repo = repo();
    let body = format!("{BODY}\nThe upgrade is low risk.\n");
    let claims = format!("{CLAIMS}JUDGEMENT The upgrade is low risk\n");
    let post = Post {
        title: TITLE,
        body: &body,
    };
    let entry = judgements(post, &claims)[0].clone();
    let good = json!({"index": 0, "digest": entry["digest"], "verdict": "upheld", "evidence": "Cargo.toml:8: a patch"});
    let with = |key: &str, value: Value| {
        let mut entry = good.clone();
        entry[key] = value;
        entry
    };
    let run = |entries: &[Value], body: &str, claims: &str| {
        let report = format!("```json\n{}\n```\n", Value::from(entries.to_vec()));
        checker(&[]).check(
            CheckInput {
                verdicts: Some(&report),
                ..input(TITLE, body, claims)
            },
            repo.path(),
        )
    };
    assert!(!check(&repo, TITLE, &body, &claims).is_ok(), "no report");
    assert!(run(std::slice::from_ref(&good), &body, &claims).is_ok());
    assert!(!run(&[with("verdict", json!("refuted"))], &body, &claims).is_ok());
    let edited = body.replace("low risk", "low-risk");
    assert!(
        !run(
            std::slice::from_ref(&good),
            &edited,
            &claims.replace("low risk", "low-risk")
        )
        .is_ok(),
        "edited"
    );
    for bad in [
        vec![with("digest", json!([]))],
        vec![with("digest", json!({"a": 1}))],
        vec![with("index", json!(false))],
        vec![with("evidence", json!([MARKER]))],
        vec![good.clone(), {
            let mut other = with("verdict", json!("refuted"));
            other["index"] = json!(1);
            other
        }],
    ] {
        let result = run(&bad, &body, &claims);
        assert!(
            result
                .problems
                .iter()
                .any(|problem| problem.message().starts_with("claims-refuter report:")),
            "{result:?}"
        );
        assert!(!format!("{result:?}").contains(MARKER));
    }
}

#[test]
fn a_claims_file_can_not_prove_itself() {
    let repo = repo();
    let body = repo.write("note.md", "Uses 9.9.9.\n");
    repo.write(
        "note.md.claims",
        "CLAIM 9.9.9 || CHECK rg -q -F 9.9.9 note.md\n",
    );
    checker(&[])
        .check_body_file(&body, "Example", repo.path(), &mut PassedChecks::new())
        .unwrap_err();
    repo.write(
        "note.md.claims",
        "QUOTE note.md:1 || TEXT Uses 9.9.9.\nPROPOSED 9.9.9\n",
    );
    checker(&[])
        .check_body_file(&body, "Example", repo.path(), &mut PassedChecks::new())
        .unwrap_err();
    repo.write("note.md.claims", "PROPOSED 9.9.9\n");
    checker(&[])
        .check_body_file(&body, "Example", repo.path(), &mut PassedChecks::new())
        .unwrap();
}

#[test]
fn a_post_needs_its_claims_file_beside_it() {
    let repo = repo();
    let body = repo.write("scratch/note.md", "Only a note.\n");
    let reasons = checker(&[])
        .check_body_file(&body, "Example", repo.path(), &mut PassedChecks::new())
        .unwrap_err();
    assert!(reasons[0].contains("claims file is missing"), "{reasons:?}");
    repo.write("scratch/note.md.claims", "NO CLAIMS\n");
    checker(&[])
        .check_body_file(
            "scratch/note.md".as_ref(),
            "Example",
            repo.path(),
            &mut PassedChecks::new(),
        )
        .unwrap();
    fs::write(&body, b"\xff\xfe").unwrap();
    checker(&[])
        .check_body_file(&body, "Example", repo.path(), &mut PassedChecks::new())
        .unwrap_err();
}

#[test]
fn an_inline_post_may_hold_no_fact() {
    let repo = repo();
    let inline =
        |title: &str, body: &str| checker(&[]).check_inline(Post { title, body }, repo.path());
    inline("Example", "Closes #7").unwrap();
    let reasons = inline("Example", "Uses 1.2.3").unwrap_err();
    assert!(reasons[0].contains("version `1.2.3`"), "{reasons:?}");
    inline("Bump to 1.2.3", "").unwrap_err();
    // Makefile is a tracked file, so the line number is a fact.
    inline("Example", "see Makefile:2").unwrap_err();
}

#[test]
fn long_text_takes_linear_time() {
    for piece in [
        "1.",
        "1.2-",
        "1.2 ms-",
        "a/",
        "a.b:",
        "https://a.",
        "a1",
        "-",
        "v1.2-rc.",
        "org/repo",
        "`",
    ] {
        let text = piece.repeat(100_000 / piece.len());
        is_fast(piece, || facts(&text, &FactKind::FILE, &BTreeSet::new()));
    }
}

#[test]
fn unusual_characters_split_facts_as_in_python() {
    let found = |text: &str| -> Vec<String> {
        facts(text, &FactKind::FILE, &BTreeSet::new())
            .into_iter()
            .map(|fact| fact.text)
            .collect()
    };
    // U+001C ends a URL and a measurement.
    assert_eq!(found("http://x.io\u{1c}rest"), ["http://x.io"]);
    assert_eq!(found("took 1.5 ms\u{1c}"), [""; 0]);
    // A combining mark, a joiner and a tie are not part of a word. A superscript is.
    for mark in ["\u{301}", "\u{200d}", "\u{203f}"] {
        assert_eq!(found(&format!("{mark}1.2.3")), ["1.2.3"], "{mark:?}");
        assert_eq!(found(&format!("#12{mark}")), ["#12"], "{mark:?}");
    }
    assert_eq!(found("\u{b2}v2.0.1"), [""; 0]);
}

#[test]
fn a_check_without_its_program_fails_with_fixed_text() {
    let repo = repo();
    for (command, name) in [
        ("rg -q x Cargo.toml", "rg"),
        ("jq -e .a data.json", "jq"),
        ("gh api user", "gh"),
        ("git rev-parse --verify HEAD", "git"),
    ] {
        let claims = format!("CLAIM a || CHECK {command}\n");
        let check = |missing: bool| {
            let (runner, calls) = Runner::new_mocked();
            calls.output(0, "", "");
            if missing {
                calls.missing();
            } else {
                calls.output(0, "", "");
            }
            let result = ClaimsChecker::new(runner, &EnvMap::new())
                .check(input("", "x", &claims), repo.path());
            // The CHECK reaches the runner, whatever is installed here.
            assert_eq!(calls.calls().len(), 2, "{command}");
            assert_eq!(calls.calls()[1].program(), name);
            result
        };
        assert!(check(false).is_ok(), "{command}");
        let result = check(true);
        assert!(!result.is_ok(), "{command}");
        let message = format!("{name} is not installed on the system PATH");
        assert!(
            result
                .describe(9)
                .iter()
                .any(|line| line.contains(&message)),
            "{command}: {:?}",
            result.describe(9)
        );
    }
}

fn grep_count(calls: &[byte_stack_core::proc::Call]) -> usize {
    calls
        .iter()
        .filter(|call| call.program() == "git" && call.args().iter().any(|arg| arg == "grep"))
        .count()
}

#[test]
fn plain_check_runs_duplicate_checks_twice() {
    let repo_a = repo();
    let duplicate_claims = "\
CLAIM a 1.0.210 || CHECK git grep -q -F '1.0.210' -- Cargo.toml
CLAIM b 1.0.210 || CHECK git grep -q -F '1.0.210' -- Cargo.toml
";
    let (runner, mock) = Runner::new_mocked();
    for _ in 0..5 {
        mock.output(0, "", "");
    }
    let result = ClaimsChecker::new(runner, &EnvMap::new())
        .check(input("", "Uses 1.0.210", duplicate_claims), repo_a.path());
    assert!(result.is_ok(), "{result:?}");
    assert_eq!(grep_count(&mock.calls()), 2);
}

const FOUND: &str = "CLAIM a 1.0.210 || CHECK git grep -q -F '1.0.210' -- Cargo.toml\n";

/// Makes a checker whose Git calls end with these exit codes, in order.
fn mocked(codes: &[i32]) -> (ClaimsChecker, RunnerMock) {
    let (runner, mock) = Runner::new_mocked();
    for &code in codes {
        mock.output(code, "", "");
    }
    (ClaimsChecker::new(runner, &EnvMap::new()), mock)
}

/// Checks `note.md` of `repo` as one reading of a command. Two Git lookups come before the CHECKs.
fn reading(
    checker: &ClaimsChecker,
    repo: &Temp,
    title: &str,
    claims: &str,
    passed: &mut PassedChecks,
) -> Result<(), String> {
    let body = repo.write("note.md", "Uses 1.0.210");
    repo.write("note.md.claims", claims);
    checker
        .check_body_file(&body, title, repo.path(), passed)
        .map_err(|lines| lines.join("\n"))
}

#[test]
fn a_passed_check_counts_for_later_readings_in_the_same_folder() {
    let repo_a = repo();
    let repo_b = repo();
    let (checker, mock) = mocked(&[0; 20]);
    let mut passed = PassedChecks::new();

    // Unlike a search, this CHECK has the same arguments in each folder.
    let claims = "CLAIM a 1.0.210 || CHECK git cat-file -e HEAD:Cargo.toml\n";
    reading(&checker, &repo_a, "", claims, &mut passed).unwrap();
    reading(&checker, &repo_a, "", claims, &mut passed).unwrap();
    assert_eq!(mock.calls().len(), 5);

    // The same body file, checked from another folder, runs its CHECK again.
    let body = repo_a.path().join("note.md");
    checker
        .check_body_file(&body, "", repo_b.path(), &mut passed)
        .unwrap();
    assert_eq!(mock.calls().len(), 8);
}

#[test]
fn a_passed_check_counts_for_its_own_body_file_only() {
    let repo = repo();
    // Unlike a search, this CHECK has the same arguments for each body file.
    let claims = "CLAIM a 1.0.210 || CHECK git cat-file -e HEAD:Cargo.toml\n";
    let (checker, mock) = mocked(&[0, 0, 0, 0, 0, 1]);
    let mut passed = PassedChecks::new();
    reading(&checker, &repo, "", claims, &mut passed).unwrap();

    let other = repo.write("other.md", "Uses 1.0.210");
    repo.write("other.md.claims", claims);
    let why = checker
        .check_body_file(&other, "", repo.path(), &mut passed)
        .unwrap_err()
        .join("\n");
    assert!(why.contains("did not pass: exit 1"), "{why}");
    assert_eq!(mock.calls().len(), 6);
}

#[test]
fn a_passed_check_settles_nothing_else_in_a_later_reading() {
    let repo = repo();
    let claims = format!("{FOUND}JUDGEMENT Safe change\n");
    let post = Post {
        title: "",
        body: "Uses 1.0.210",
    };
    let digest = &judgements(post, &claims)[0]["digest"];
    let verdicts =
        json!([{"index": 0, "digest": digest, "verdict": "upheld", "evidence": "Cargo.toml:7"}]);
    repo.write("note.md.refuter.md", format!("```json\n{verdicts}\n```\n"));
    let (checker, mock) = mocked(&[0; 20]);
    let mut passed = PassedChecks::new();
    reading(&checker, &repo, "", &claims, &mut passed).unwrap();

    let why = reading(&checker, &repo, "Ships 9.9.9", &claims, &mut passed).unwrap_err();
    assert!(why.contains("uncovered version `9.9.9`"), "{why}");
    assert!(why.contains("no upheld claims-refuter verdict"), "{why}");

    let claims = format!("{FOUND}CLAIM bad || CHECK git grep -q x | tee out\n");
    let why = reading(&checker, &repo, "", &claims, &mut passed).unwrap_err();
    assert!(
        why.contains("another CHECK in this file is refused"),
        "{why}"
    );
    assert_eq!(grep_count(&mock.calls()), 1);
}

#[test]
fn a_passed_check_hides_no_other_check() {
    let repo = repo();
    let other = "CLAIM b 1.0.210 || CHECK git grep -q -F '1.0.210' -- CHANGELOG.md\n";
    let both = format!("{FOUND}{other}");

    let (checker, mock) = mocked(&[0, 0, 0, 1]);
    let why = reading(&checker, &repo, "", &both, &mut PassedChecks::new()).unwrap_err();
    assert!(
        why.contains("claims line 2: CHECK (git grep) did not pass: exit 1"),
        "{why}"
    );
    assert_eq!(grep_count(&mock.calls()), 2);

    let (checker, mock) = mocked(&[0, 0, 0, 0, 0, 1]);
    let mut passed = PassedChecks::new();
    reading(&checker, &repo, "", FOUND, &mut passed).unwrap();
    let why = reading(&checker, &repo, "", other, &mut passed).unwrap_err();
    assert!(
        why.contains("claims line 1: CHECK (git grep) did not pass: exit 1"),
        "{why}"
    );
    assert_eq!(grep_count(&mock.calls()), 2);
}

#[test]
fn a_check_that_stands_twice_in_one_file_runs_twice() {
    let repo = repo();
    let (checker, mock) = mocked(&[0, 0, 0, 1]);
    let why = reading(
        &checker,
        &repo,
        "",
        &FOUND.repeat(2),
        &mut PassedChecks::new(),
    )
    .unwrap_err();
    assert!(
        why.contains("claims line 2: CHECK (git grep) did not pass: exit 1"),
        "{why}"
    );
    assert_eq!(grep_count(&mock.calls()), 2);
}

#[test]
fn a_failed_check_runs_again_in_the_next_reading() {
    let repo = repo();
    let (checker, mock) = mocked(&[0, 0, 1, 0, 0, 1]);
    let mut passed = PassedChecks::new();
    for _ in 0..2 {
        reading(&checker, &repo, "", FOUND, &mut passed).unwrap_err();
    }
    assert_eq!(grep_count(&mock.calls()), 2);
}
