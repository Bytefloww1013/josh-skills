//! The claims gate: what `gh` may post, and what it may not.

use std::path::PathBuf;

use serde_json::json;

use crate::common::{World, run_hook};

const CLAIMS: &str = "CLAIM version 2.1.0 || CHECK git grep -q --untracked -F 2.1.0 -- src/lib.rs\n\
    QUOTE src/lib.rs:2 || TEXT pub const V: &str = \"2.1.0\";\n";

/// A project with a fact in it, and a body file that states the fact.
struct Desk {
    world: World,
    body: PathBuf,
}

impl Desk {
    fn new() -> Self {
        let world = World::new();
        world.write(
            "project/src/lib.rs",
            "pub fn f() {}\npub const V: &str = \"2.1.0\";\n",
        );
        let body = world.write("post.md", "Ships 2.1.0, set at src/lib.rs:2.\n");
        Self { world, body }
    }

    /// A desk whose body file has claims that pass.
    fn with_claims() -> Self {
        let desk = Self::new();
        desk.claim(CLAIMS);
        desk
    }

    fn claim(&self, claims: &str) {
        self.world.write("post.md.claims", claims);
    }

    /// Puts the body file's quoted path in for `{B}` and the home folder for `{H}`.
    fn fill(&self, command: &str) -> String {
        let home = self.world.home.display().to_string();
        command
            .replace("{B}", &format!("'{}'", self.body.display()))
            .replace("{H}", &home)
    }

    fn denial(&self, command: &str) -> String {
        self.world.bash(&self.fill(command)).denial()
    }

    fn refuses(&self, says: &str, commands: &[&str]) {
        for command in commands {
            let denial = self.denial(command);
            assert!(
                denial.contains(says) && !denial.is_empty(),
                "{command}\nwant {says:?}: {denial:?}"
            );
        }
    }

    fn allows(&self, commands: &[&str]) {
        for command in commands {
            let answer = self.world.bash(&self.fill(command));
            assert!(answer.is_silent(), "{command}\n{answer:?}");
        }
    }
}

#[test]
fn a_body_file_needs_claims_that_pass_now() {
    let desk = Desk::new();
    let post = "gh issue create --title 'Release' --body-file {B}";
    desk.refuses(
        "claims file is missing",
        &[post, "gh pr comment 3 --body \"$(cat {B})\""],
    );
    desk.claim(&CLAIMS.replace("-F 2.1.0", "-F 2.1.9"));
    desk.refuses(
        "claims line 1: CHECK (git grep) did not pass: exit 1",
        &[post],
    );
    desk.claim(&CLAIMS.replace("src/lib.rs:2 ||", "src/lib.rs:1 ||"));
    desk.refuses("claims line 2: QUOTE did not pass", &[post]);
    desk.claim(CLAIMS);
    desk.allows(&[
        post,
        "gh pr edit 3 -F{B}",
        "gh pr edit 3 --body-file={B}",
        "gh pr comment 3 --body \"$(cat {B})\"",
        "gh pr comment \"$PR\" --body-file {B}",
    ]);
    desk.refuses(
        "uncovered #N `#4`",
        &["gh issue create --title 'Release, see #4' --body-file {B}"],
    );
}

#[test]
fn a_relative_body_file_counts_from_the_folder_of_the_call() {
    let desk = Desk::with_claims();
    desk.allows(&["cd '{H}/project' && gh pr create -t x --body-file=../post.md"]);
    desk.refuses(
        "can't read the body file",
        &["cd '{H}/project' && gh pr create -t x --body-file=post.md"],
    );
    desk.refuses(
        "relative path",
        &["cd \"$SOMEWHERE\" && gh pr create -t x --body-file=post.md"],
    );
}

#[test]
fn text_on_the_command_line_must_hold_no_fact() {
    let desk = Desk::new();
    desk.refuses("version `2.1.0`", &[
        "gh pr comment 3 --body 'Fixed in 2.1.0'",
        "gh pr new --title t --body 'Fixed in 2.1.0'",
        "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\nIt's \"done\" in 2.1.0\nEOF\n)\"",
        "bash -c \"gh pr comment 3 --body 'in 2.1.0'\"",
        "GH_REPO=a/b gh pr comment 3 --body 'in 2.1.0'",
        "gh pr edit 3 --title 'Release 2.1.0'",
    ]);
    desk.refuses("path:line", &["gh issue comment 3 -b 'see src/lib.rs:2'"]);
    desk.refuses(
        "url",
        &[
            "gh pr review 3 --comment --body='docs at https://example.com/x'",
            "gh issue comment 3 -F - <<'EOF'\nhttps://example.com\nEOF",
        ],
    );
    desk.allows(&[
        "gh pr comment 3 --body 'Thanks, done in #4.'",
        "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\nIt's \"done\" now\nEOF\n)\"",
        "gh issue comment 3 -F - <<'EOF'\nthanks\nEOF",
        "gh pr comment 3 --body 'It costs $5 and `x` stays'",
    ]);
}

#[test]
fn a_text_that_only_the_shell_knows_is_refused() {
    let desk = Desk::new();
    desk.refuses(
        "computed by the shell",
        &[
            "gh pr create --title t --body \"$BODY\"",
            "gh pr create --title t --body \"$(date)\"",
            "gh issue comment 3 $ARGS",
        ],
    );
    desk.refuses(
        "standard input",
        &[
            "some-tool | gh issue comment 3 -F -",
            "gh issue comment 3 -F - < notes.txt",
        ],
    );
    for (option, kind, value) in [
        ("--body-file", "a literal path", "$R/body.md"),
        ("--body-file", "a literal path", "${R}/b.md"),
        ("--body-file", "a literal path", "$(pwd)/b.md"),
        ("--body-file", "a literal path", "`pwd`/b.md"),
        ("--title", "literal text", "$T"),
    ] {
        let denial = desk.denial(&format!("gh issue create {option} \"{value}\""));
        for part in [
            &*format!("{option} requires {kind}"),
            "can't read a shell variable or command substitution",
            "\"<bmode directory>/scripts/assets.py\" resolve references claims.md",
            "\"<bmode directory>/scripts/assets.py\" resolve scripts check_claims.py",
            "--body-file <literal path>",
        ] {
            assert!(denial.contains(part), "{value}: {part}: {denial}");
        }
        assert!(!denial.contains(value), "{denial}");
    }
}

#[test]
fn a_variable_with_a_literal_value_counts_as_its_value() {
    let desk = Desk::with_claims();
    desk.allows(&["R='{H}'; gh issue create --title x --body-file \"$R/post.md\""]);
    desk.refuses(
        "can't read the body file",
        &["R=/abs/path; gh issue create --body-file \"$R/body.md\""],
    );
    desk.refuses("2.1.0", &["T='in 2.1.0'; gh pr comment 3 --body \"$T\""]);
    desk.refuses(
        "literal path",
        &["R='{H}'; R=$(pwd); gh issue create -t x --body-file \"$R/post.md\""],
    );
}

#[test]
fn a_wrapper_does_not_hide_a_post() {
    let desk = Desk::new();
    let post = "gh pr comment 3 --body 'in 2.1.0'";
    for wrapped in [
        "timeout 5 {}",
        "env -u GH_TOKEN {}",
        "sudo -u me {}",
        "rtk {}",
        "{ {}; }",
        "if true; then {}; fi",
        "( {} )",
        "command {}",
        "/usr/bin/{}",
        "g\"\"{}",
        "echo \"$({})\"",
    ] {
        let command = if wrapped.starts_with("g\"") {
            post.replacen("gh", "g\"\"h", 1)
        } else {
            wrapped.replace("{}", post)
        };
        desk.refuses("2.1.0", &[&command]);
    }
    desk.refuses(
        "Claims gate refused",
        &[
            "eval \"$PREFIX gh pr comment 3 --body 'in 2.1.0'\"",
            "$GH pr comment 3 --body 'in 2.1.0'",
            "gh pr comment 3 --body 'in 2.1.0",
        ],
    );
}

#[test]
fn a_command_that_posts_nothing_passes() {
    let desk = Desk::new();
    desk.allows(&[
        "gh issue view 3 --comments",
        "gh pr review 3 --approve && gh pr create --fill",
        "gh pr review \"$PR\" --approve",
        "gh pr edit \"$PR\" --add-label bug",
        "gh pr create --dry-run --title t --body 'in 2.1.0'",
        "rg -n \"gh pr create --body 2.1.0\" . ; echo gh issue comment 3 --body 2.1.0",
        "echo 'unbalanced",
    ]);
}

#[test]
fn the_same_command_must_not_change_what_the_gate_has_read() {
    let desk = Desk::with_claims();
    desk.refuses(
        "same command can still change",
        &[
            "echo hi > {B} && gh pr comment 3 --body-file {B}",
            "echo 'NO CLAIMS' > '{H}/post.md.claims'; gh pr comment 3 --body-file {B}",
            "echo ok > '{H}/post.md.refuter.md'; gh pr comment 3 --body-file {B}",
            "cat > {B} <<'EOF'\nnew text\nEOF\ngh pr comment 3 --body-file {B}",
            "echo hi | tee {B} && gh pr comment 3 --body-file {B}",
            "cp other.md {B} && gh pr comment 3 --body-file {B}",
            "cp dir/post.md '{H}' && gh pr comment 3 --body-file {B}",
            "sed -i s/a/b/ {B}; gh pr comment 3 --body-file {B}",
            "rm {B}; gh pr comment 3 --body-file {B}",
            "rm '{H}'/post* ; gh pr comment 3 --body-file {B}",
            "curl -s -o {B} https://example.test/x; gh pr comment 3 --body-file {B}",
            "python3 -c \"open('{H}/post.md','w').write('x')\"; gh pr comment 3 --body-file {B}",
            "echo hi > \"$TARGET\"; gh pr comment 3 --body-file {B}",
            "(sleep 1; echo hi > {B}) & gh pr comment 3 --body-file {B}",
            "for i in 1 2; do gh pr comment 3 --body-file {B}; echo hi > {B}; done",
            "gh pr comment 3 --body-file {B} | tee {B}",
            "gh pr comment 3 --body-file {B} > {B}",
            "echo hi > {B} && gh pr comment 3 --body \"$(cat {B})\"",
            "echo hi > {B} && gh api repos/o/r/issues/3/comments -F body=@{B}",
        ],
    );
    desk.allows(&[
        "gh pr comment 3 --body-file {B} && rm {B}",
        "gh pr comment 3 --body-file {B} 2>&1 | tail -1",
        "echo hi > '{H}/other.md' && gh pr comment 3 --body-file {B}",
        "python3 check_claims.py {B} && gh pr comment 3 --body-file {B}",
        "git add -A && git commit -qm x && gh pr comment 3 --body-file {B}",
    ]);
}

#[test]
fn a_rest_call_that_posts_text_is_gated() {
    let desk = Desk::new();
    desk.refuses(
        "claims file is missing",
        &[
            "gh api repos/o/r/issues/3/comments -F body=@{B}",
            "gh api repos/o/r/issues/3/comments --field=body=@{B}",
            "gh api \"repos/$REPO/pulls/3/reviews\" -F body=@{B} -f event=COMMENT",
        ],
    );
    desk.refuses("version `2.1.0`", &[
        "gh api repos/o/r/issues -f title='Release 2.1.0'",
        "gh api repos/o/r/issues/3/comments -f body='in 2.1.0'",
        "gh api -X PATCH /repos/o/r/issues/comments/9 -f body='in 2.1.0'",
        "gh api --method POST repos/o/r/pulls -f title=x -f body='in 2.1.0' -f head=a -f base=b",
        "gh api repos/o/r/pulls/3/reviews -f 'comments[][body]=in 2.1.0'",
        "gh api https://api.github.com/repos/o/r/issues/3/comments -f body='in 2.1.0'",
        "gh api \"$URL\" -f body='in 2.1.0'",
        "sudo gh api repos/o/r/issues/3/comments -f body='in 2.1.0'",
    ]);
    desk.refuses(
        "computed by the shell",
        &[
            "gh api repos/o/r/issues/3/comments -f body=\"$BODY\"",
            "gh api repos/o/r/issues/3/comments $ARGS",
        ],
    );
    desk.allows(&[
        "gh api repos/o/r/issues/3/comments",
        "gh api repos/o/r/issues/3/comments -f body='Thanks, done.'",
        "gh api repos/o/r/issues/3/comments -f body='@dev thanks'",
        "gh api repos/o/r/issues/3/labels -f 'labels[]=v2.1.0'",
        "gh api -X PATCH \"repos/$REPO/issues/3\" -f state=closed",
        "gh api -X DELETE repos/o/r/issues/comments/9",
        "gh api -X PUT repos/o/r/pulls/3/merge -f merge_method=squash",
        "gh api -X POST repos/o/r/git/refs -f ref=refs/heads/v2.1.0 -f sha=\"$SHA\"",
        "gh api -X GET search/issues -f q='2.1.0'",
    ]);
    desk.claim(CLAIMS);
    desk.allows(&["gh api repos/o/r/issues/3/comments -F body=@{B}"]);
}

#[test]
fn a_request_file_is_read_for_its_text() {
    let desk = Desk::new();
    desk.world.write_json(
        "facts.json",
        &json!({"event": "COMMENT", "comments": [{"path": "a", "body": "in 2.1.0"}]}),
    );
    desk.world.write_json(
        "plain.json",
        &json!({"body": "Thanks", "labels": ["v2.1.0"]}),
    );
    desk.refuses(
        "claims file is missing",
        &["gh api repos/o/r/pulls/3/reviews --input '{H}/facts.json'"],
    );
    desk.refuses("not JSON", &["gh api repos/o/r/issues --input {B}"]);
    desk.refuses(
        "literal path",
        &["gh api repos/o/r/issues --input \"$FILE\""],
    );
    desk.refuses(
        "2.1.0",
        &["gh api repos/o/r/issues --input - <<'EOF'\n{\"title\": \"in 2.1.0\"}\nEOF"],
    );
    desk.refuses(
        "standard input",
        &["some-tool | gh api repos/o/r/issues --input -"],
    );
    desk.allows(&["gh api repos/o/r/issues --input '{H}/plain.json'"]);
}

#[test]
fn a_graphql_mutation_that_posts_text_is_gated() {
    let desk = Desk::new();
    let add = "mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }";
    desk.world.write("add.graphql", add);
    desk.refuses("version `2.1.0`", &[
        &format!("gh api graphql -f query='{add}' -f id=x -f body='in 2.1.0'"),
        "gh api graphql -f query='mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { id } }'",
        "gh api graphql -F query=@'{H}/add.graphql' -f id=x -f body='in 2.1.0'",
    ]);
    desk.refuses(
        "computed by the shell",
        &[
            "gh api graphql -f query=\"$QUERY\"",
            &format!("gh api graphql -f query='{add}' -f id=x -f body=\"$BODY\""),
        ],
    );
    desk.refuses(
        "claims file is missing",
        &[&format!(
            "gh api graphql -f query='{add}' -f id=x -F body=@{{B}}"
        )],
    );
    desk.allows(&[
        "gh api graphql -f query='query { viewer { login } }'",
        &format!("gh api graphql -f query='{add}' -f id=\"$ID\" -f body='Thanks'"),
        "gh api graphql -f query='mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { \
         thread { isResolved } } }' -f threadId=\"$T\"",
    ]);
}

#[test]
fn a_pipe_as_a_body_file_does_not_stop_the_gate() {
    let desk = Desk::new();
    let made = std::process::Command::new("mkfifo")
        .arg(desk.world.home.join("pipe.md"))
        .status();
    assert!(made.expect("mkfifo starts").success());
    desk.refuses(
        "can't read the body file",
        &["gh pr comment 3 --body-file '{H}/pipe.md'"],
    );
}

#[test]
fn the_switch_turns_the_gate_off() {
    let mut desk = Desk::new();
    desk.world.set("CLAIMS_GUARD", "0");
    desk.allows(&["gh pr comment 3 --body 'Fixed in 2.1.0'"]);
}

#[test]
fn an_antigravity_post_is_gated() {
    let desk = Desk::new();
    let ask = |command: &str| {
        let args = json!({"CommandLine": command, "Cwd": desk.world.project});
        let data =
            json!({"conversationId": "c", "toolCall": {"name": "run_command", "args": args}});
        run_hook(desk.world.env().clone(), data.to_string().as_bytes()).json()["decision"].clone()
    };
    assert_eq!(ask("gh pr comment 3 --body 'in 2.1.0'"), "deny");
    assert_ne!(ask("gh pr comment 3 --body 'thanks'"), "deny");
}

#[test]
fn a_refused_command_runs_no_check() {
    let desk = Desk::with_claims();
    // Another guard refuses the command, so its answer must be the only one.
    let folder = ["plugins", "cache", "josh-skills", "byte-stack", "1.0.0"].join("/");
    let command =
        format!("echo '{{H}}/.claude/{folder}/x' > a.sh; gh pr comment 3 --body 'in 2.1.0'");
    let denial = desk.denial(&command);
    assert!(
        denial.contains("versioned") && !denial.contains("Claims gate"),
        "{denial}"
    );
}
