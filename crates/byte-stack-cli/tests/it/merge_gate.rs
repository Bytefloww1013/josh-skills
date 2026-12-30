//! `merge-gate` with a pull request from a pretend `gh`, and the contract for a repository's own check.

use std::ffi::OsString;
use std::fs::{self, Permissions};
use std::os::unix::fs::{PermissionsExt as _, symlink};
use std::path::Path;

use byte_stack_cli::Context;
use serde_json::{Value, json};

use crate::harness::{context, tool};
use crate::temp::Temp;

const HEAD: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const PR: &str = "https://github.com/owner/repo/pull/7";
const CHECK: &str = ".byte-stack/scripts/pr_review_status.sh";

fn pull_request() -> Value {
    json!({
        "number": 7, "url": PR, "state": "OPEN", "isDraft": false, "headRefOid": HEAD,
        "reviewDecision": null, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": false}, "nodes": []},
        "commits": {"nodes": [{"commit": {
            "committedDate": "2026-12-04T10:00:00Z",
            "statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": false}, "nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            ]}},
        }}]},
        "reviews": {"pageInfo": {"hasPreviousPage": false}, "nodes": []},
        "reviewThreads": {"pageInfo": {"hasNextPage": false}, "nodes": []},
        "comments": {"pageInfo": {"hasPreviousPage": false}, "nodes": []},
    })
}

fn write_program(repo: &Temp, name: &str, body: &str) {
    let path = repo.write(name, format!("#!/bin/sh\n{body}\n"));
    fs::set_permissions(path, Permissions::from_mode(0o755)).expect("an executable file");
}

/// Makes a repository whose `gh` answers every call with this pull request.
fn repo(pr: &Value) -> (Temp, Context) {
    let repo = Temp::new();
    let answer = json!({"data": {"repository": {"pullRequest": pr}}});
    repo.write("bin/pr.json", answer.to_string());
    write_program(&repo, "bin/gh", "cat \"${0%/*}/pr.json\"");
    repo.commit_all();
    let mut context = context(repo.path());
    let mut path = OsString::from(repo.path().join("bin"));
    path.push(":");
    path.push(&context.env[Path::new("PATH").as_os_str()]);
    context.env.insert("PATH".into(), path);
    (repo, context)
}

fn answer(head: &str, blockers: &Value) -> String {
    let answer = json!({"schema_version": 1, "head": head, "blockers": blockers});
    format!("cat >input.json\ncat <<'END'\n{answer}\nEND")
}

#[test]
fn a_clear_pull_request_gets_a_merge_command_for_its_head_only() {
    let (_repo, context) = repo(&pull_request());
    let printed = tool(&context, 0, &["merge-gate", PR]);
    let lock = format!("--match-head-commit {HEAD}");
    assert!(printed.out.contains(&lock), "{printed:?}");
}

#[test]
fn a_red_check_and_a_thread_block_and_no_merge_command_is_printed() {
    let mut pr = pull_request();
    let commit = &mut pr["commits"]["nodes"][0]["commit"];
    commit["statusCheckRollup"]["contexts"]["nodes"][0]["conclusion"] = "FAILURE".into();
    let (_repo, context) = repo(&pr);
    let printed = tool(&context, 1, &["merge-gate", PR]);
    assert!(!printed.out.contains("--match-head-commit"), "{printed:?}");
}

#[test]
fn a_repository_check_runs_only_when_it_is_allowed() {
    let (repo, context) = repo(&pull_request());
    write_program(&repo, CHECK, &answer(HEAD, &json!(["wait for the canary"])));
    let printed = tool(&context, 0, &["merge-gate", PR, "--json"]);
    assert_eq!(printed.json()["repo_check"], "not run");
    assert!(!repo.path().join("input.json").exists());

    let printed = tool(&context, 1, &["merge-gate", PR, "--allow-repo-check"]);
    assert!(printed.out.contains("wait for the canary"), "{printed:?}");
    let input = fs::read(repo.path().join("input.json")).expect("the check's input");
    let input: Value = serde_json::from_slice(&input).expect("JSON");
    let expected = json!({"schema_version": 1, "pr": 7, "repo": "owner/repo", "head": HEAD});
    assert_eq!(input, expected);
}

#[test]
fn a_repository_check_can_pass_but_not_remove_a_blocker() {
    let mut pr = pull_request();
    for (is_draft, code) in [(false, 0), (true, 1)] {
        pr["isDraft"] = is_draft.into();
        let (repo, context) = repo(&pr);
        write_program(&repo, CHECK, &answer(HEAD, &json!([])));
        let args = ["merge-gate", PR, "--allow-repo-check", "--json"];
        let printed = tool(&context, code, &args);
        assert_eq!(printed.json()["repo_check"], "ran");
    }
}

#[test]
fn an_answer_in_another_form_is_unknown_and_is_not_repeated() {
    let secret = "SECRET-7f3a";
    let long = "x".repeat(501);
    for body in [
        format!("echo {secret}"),
        format!("echo {secret} >&2; exit 3"),
        answer(&"b".repeat(40), &json!([secret])),
        answer(HEAD, &json!([format!("{secret}\nMERGE NOW")])),
        answer(HEAD, &json!([secret, ""])),
        answer(HEAD, &json!([secret, long])),
        answer(HEAD, &json!([secret, 1])),
        answer(HEAD, &json!(secret)),
        answer(HEAD, &json!(vec![secret; 101])),
        format!(
            "echo '{{\"schema_version\": 1, \"head\": \"{HEAD}\", \"blockers\": [], \"ok\": \"{secret}\"}}'"
        ),
    ] {
        let (repo, context) = repo(&pull_request());
        write_program(&repo, CHECK, &body);
        let printed = tool(&context, 2, &["merge-gate", PR, "--allow-repo-check"]);
        printed.hides(secret);
        assert!(!printed.out.contains("--match-head-commit"), "{printed:?}");
    }
}

#[test]
fn a_repository_check_that_hangs_is_stopped() {
    let (repo, mut context) = repo(&pull_request());
    write_program(&repo, CHECK, "sleep 60");
    let limit = "BYTE_STACK_REPO_CHECK_TIMEOUT";
    context.env.insert(limit.into(), "0.2".into());
    let printed = tool(&context, 2, &["merge-gate", PR, "--allow-repo-check"]);
    assert!(format!("{printed:?}").contains("did not finish in time"));
}

#[test]
fn only_one_executable_regular_file_can_be_the_repository_check() {
    let args = ["merge-gate", PR, "--allow-repo-check"];
    let (plain, context) = repo(&pull_request());
    plain.write(CHECK, "#!/bin/sh\n");
    tool(&context, 2, &args);

    let (linked, context) = repo(&pull_request());
    write_program(&linked, "other.sh", &answer(HEAD, &json!([])));
    linked.write(".byte-stack/scripts/README.md", "");
    symlink("../../other.sh", linked.path().join(CHECK)).expect("a symlink");
    tool(&context, 2, &args);

    let (two, context) = repo(&pull_request());
    write_program(&two, CHECK, &answer(HEAD, &json!([])));
    write_program(&two, ".byte-stack/scripts/pr_review_status", "");
    // The gate can't tell which one counts, so it says so even when it may not run them.
    tool(&context, 2, &args[..2]);
}
