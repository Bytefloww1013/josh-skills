//! The claims gate: what `gh` may post, and what it may not.

use std::path::PathBuf;

use byte_stack_core::proc::{Call, Runner};
use byte_stack_hook::{Hook, Reply};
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

    fn refuses_matching(&self, wants: &[&str], omits: &[&str], commands: &[&str]) {
        for command in commands {
            let denial = self.denial(command);
            assert!(!denial.is_empty(), "{command}\nwant refusal");
            for part in wants {
                assert!(
                    denial.contains(part),
                    "{command}\nwant {part:?}: {denial:?}"
                );
            }
            for part in omits {
                assert!(
                    !denial.contains(part),
                    "{command}\nwant no {part:?}: {denial:?}"
                );
            }
        }
    }

    fn allows(&self, commands: &[&str]) {
        for command in commands {
            let answer = self.world.bash(&self.fill(command));
            assert!(answer.is_silent(), "{command}\n{answer:?}");
        }
    }

    /// Runs `command` through a mocked runner with `answers` passing outputs queued, returning the
    /// reply and every program call that the hook made.
    fn bash_mocked(&self, command: &str, answers: usize) -> (Reply, Vec<Call>) {
        self.bash_mocked_codes(command, &vec![0; answers])
    }

    /// Like [`Self::bash_mocked`], with the exit code of each program call in order.
    fn bash_mocked_codes(&self, command: &str, codes: &[i32]) -> (Reply, Vec<Call>) {
        let (runner, mock) = Runner::new_mocked();
        for &code in codes {
            mock.output(code, "", "");
        }
        let mut env = self.world.env().clone();
        env.entry("CLAUDE_PROJECT_DIR".into())
            .or_insert_with(|| self.world.project.clone().into());
        let data = json!({
            "hook_event_name": "PreToolUse",
            "session_id": "shell",
            "cwd": self.world.project,
            "tool_name": "Bash",
            "tool_input": {"command": self.fill(command)},
        });
        let reply = Hook::new(runner, env).run(data.to_string().as_bytes());
        (reply, mock.calls())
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
            "\"<bmode directory>/bin/launch.sh\" byte-stack assets resolve references claims.md",
            "\"<bmode directory>/bin/launch.sh\" byte-stack check-claims <file>",
            "--body-file <literal path>",
        ] {
            assert!(denial.contains(part), "{value}: {part}: {denial}");
        }
        assert!(!denial.contains(value), "{denial}");
    }
}

#[test]
fn a_computed_word_beside_a_known_text_is_refused() {
    let desk = Desk::with_claims();
    desk.refuses(
        "computed by the shell",
        &[
            "gh issue create --title 'Safe title' $ARGS",
            "gh pr create --title 'Safe title' $ARGS",
            "gh pr create --title 'Safe title' \"$ARG\"",
            "gh pr edit 3 $ARGS",
            "gh issue edit 3 $ARGS",
            "gh pr review 3 --comment $ARGS",
            "gh pr comment 3 --body 'Thanks' $ARGS",
            "gh pr comment 3 --body-file {B} $ARGS",
            "gh pr comment 3 --body-file {B} $(options)",
            // A target that can hold more words, stands beside another one, or has all of the text.
            "gh pr comment $PR --body-file {B}",
            "gh pr edit \"$PR\" $ARGS",
            "gh pr edit \"$PR\" \"$ARG\"",
            "gh pr edit 3 \"$ARG\"",
            "gh pr edit \"--$NAME\" --add-label bug",
            "gh pr comment \"$PR\"",
            // The value of an option can hold more flags too.
            "gh pr edit 3 --add-label $LABEL",
            "gh pr comment 3 --body-file {B} -R $REPO",
            "gh -R $REPO pr comment 3 --body-file {B}",
        ],
    );
    desk.allows(&[
        "gh pr comment \"$PR\" --body-file {B}",
        "gh pr comment --body-file {B} \"$PR\"",
        "gh pr comment \"$(gh pr view --json number --jq .number)\" --body-file {B}",
        "PR=3; gh pr comment $PR --body-file {B}",
        "gh pr review \"$PR\" --approve",
        "gh pr edit \"$PR\" --add-label bug",
        "gh pr edit \"$PR\" --add-label \"$LABEL\" --remove-label=\"$OLD\"",
        "gh issue create --title x --body-file {B} --label \"$LABEL\" -R \"$REPO\"",
    ]);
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
            // A block that runs nothing still empties its file.
            "case x in x) ;; esac > {B} && gh pr comment 3 --body-file {B}",
            "case x in x) ;; esac > '{H}/post.md.claims'; gh pr comment 3 --body-file {B}",
            "case x in x) ;; esac > \"$TARGET\"; gh pr comment 3 --body-file {B}",
            "((1)) > {B}; gh pr comment 3 --body-file {B}",
            // The shell empties the file before the first branch runs.
            "if true; then gh pr comment 3 --body-file {B}; else true; fi > {B}",
            "if gh pr comment 3 --body-file {B}; then true; fi > {B}",
        ],
    );
    desk.allows(&[
        "gh pr comment 3 --body-file {B} && rm {B}",
        "gh pr comment 3 --body-file {B} 2>&1 | tail -1",
        "echo hi > '{H}/other.md' && gh pr comment 3 --body-file {B}",
        "case x in x) ;; esac > '{H}/other.md'; gh pr comment 3 --body-file {B}",
        "case x in x) ;; esac < {B}; gh pr comment 3 --body-file {B}",
        "gh pr comment 3 --body-file {B}; case x in x) ;; esac > {B}",
        "if true; then gh pr comment 3 --body-file {B}; else true; fi > '{H}/log'",
        "byte-stack check-claims {B} && gh pr comment 3 --body-file {B}",
        "git add -A && git commit -qm x && gh pr comment 3 --body-file {B}",
    ]);
}

#[test]
fn nothing_that_runs_beside_the_post_may_change_its_files() {
    let desk = Desk::with_claims();
    desk.refuses(
        "same command can still change",
        &[
            "gh pr comment 3 --body-file {B} |& tee {B}",
            "gh pr comment 3 --body-file {B} | { true; echo evil > {B}; }",
            "gh pr comment 3 --body-file {B} | (true && echo evil > {B})",
            "gh pr comment 3 --body-file {B} |\n tee '{H}/post.md.claims'",
            "gh pr comment 3 --body-file {B} | cat | tee '{H}/post.md.refuter.md'",
            "gh pr comment 3 --body-file {B} | if true; then tee {B}; fi",
            "gh pr comment 3 --body-file {B} | case x in x) cat;; esac > {B}",
            "gh pr comment 3 --body-file {B} | case x in x) ;; esac > {B}",
            "gh pr comment 3 --body-file {B} | if true; then true; else case a in b) ;; esac; fi > {B}",
            "(gh pr comment 3 --body-file {B}; true) | tee {B}",
            "gh pr comment 3 --body-file {B} | { true || false; cat; } > {B}",
            "bash -c \"gh pr comment 3 --body-file {B} | tee {B}\"",
            "bash -c \"gh pr comment 3 --body-file {B} & echo evil > {B}\"",
            "while gh pr comment 3 --body-file {B}; do echo evil > {B}; done",
            "cat <(gh pr comment 3 --body-file {B}) <(echo evil > {B})",
            "post() { gh pr comment 3 --body-file {B}; }; echo evil > {B}; post",
        ],
    );
    desk.allows(&[
        "gh pr comment 3 --body-file {B} && rm {B}",
        "gh pr comment 3 --body-file {B} || rm {B}",
        "gh pr comment 3 --body-file {B} 2>&1 | tail -1",
        "gh pr comment 3 --body-file {B} |& tail -1; rm {B}",
        "gh pr comment 3 --body-file {B} && echo x | tee {B}",
        "{ gh pr comment 3 --body-file {B}; rm {B}; } | cat",
        // Quoted words are no loop.
        "gh pr comment 3 --body-file {B} && echo 'do it, then done & dusted' && rm {B}",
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
            "gh api $ARGS",
            "gh api $ARGS repos/o/r/issues/3/comments",
            "gh api \"$FLAG\" repos/o/r/issues/3/comments",
            "gh api repos/$REPO/issues/3/comments -f body='Thanks'",
            "gh api repos/o/r/issues/3/comments -f id=$ID",
            "gh api repos/o/r/issues/3/comments -H $HDR",
            "gh api repos/o/r/issues/3/comments --jq=$QUERY",
            "gh api -X GET repos/o/r/issues/3/comments -H $HDR",
            "gh api -X $METHOD repos/o/r/issues/3/comments",
            "gh api repos/o/r/issues/3/comments --input $FILE",
        ],
    );
    desk.allows(&[
        "gh api repos/o/r/issues/3/comments -H \"$HDR\" -f body='Thanks'",
        "gh api \"repos/$REPO/issues/3/comments\" -f body='Thanks'",
        "gh api -H \"$AUTH\" user",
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
fn a_graphql_call_can_not_hide_its_mutation() {
    let desk = Desk::new();
    let read = "-f query='query { viewer { login } }'";
    let post =
        "-f query='mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { id } }'";
    let whole = |input: &str| {
        format!(
            "gh api graphql -f query='mutation($req: CreateIssueInput!) {{ createIssue({input}) {{ issue {{ id }} }} }}'"
        )
    };
    desk.refuses(
        "computed by the shell",
        &[
            &format!("gh api graphql {read} -f query=\"$MUTATION\""),
            &format!("gh api graphql -f query=\"$MUTATION\" {read}"),
            &format!("gh api graphql {read} -F query=@\"$FILE\""),
            &format!("gh api graphql {read} -f \"$FIELD\""),
            &format!("gh api graphql {read} -f \"$NAME=x\""),
            &format!("gh api graphql {read} $ARGS"),
            "gh api graphql --input '{H}/request.json' $ARGS",
            &format!("{} -f \"req[body]=$BODY\"", whole("input: $req")),
            // Without quotes, an ID can hold more fields.
            "gh api graphql -f query='mutation($id: ID!) { addComment(input: {subjectId: $id, body: \"Thanks\"}) { id } }' \
             -f id=$ID",
            &format!("gh api graphql {read} -f id=$ID"),
            &format!("gh api graphql {read} -H $HDR"),
            "gh api graphql -f query='mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { \
             thread { isResolved } } }' -f threadId=$T",
        ],
    );
    let fact = "-f 'req[body]=Fixed in 2.1.0'";
    let noted = |input: &str| format!("{} -f 'req[note]=Fixed in 2.1.0'", whole(input));
    desk.refuses(
        "version `2.1.0`",
        &[
            &format!("{} {fact}", whole("input: $req")),
            &format!("{} {fact}", whole("input:$req")),
            &format!("{} {fact}", whole("input : # the text\n , $req")),
            &format!("{} -f 'req[note]=Fixed in 2.1.0'", whole("input:\n$req")),
            // A `#` in a string starts no comment.
            &noted("a: \"x # y\", input: $req"),
            &noted("a: \"x \\\" # y\", input: $req"),
            &noted("a: \"\\\\\", input: # \"\n $req"),
            &noted("a: \"\", input: # \"\n $req"),
            &noted("a: \"\"\"x \" # y\"\"\", input: $req"),
            &noted("a: \"\"\"x \\\"\"\" # y\"\"\", input: $req"),
            // A quote in a comment starts no string, and a carriage return ends a comment.
            &noted("# it is 5\" wide\n input: # \"\n $req"),
            &noted("# note\r input: $req"),
            "gh api graphql -f query='mutation($p: UpdatePullRequestInput!) { updatePullRequest(input: $p) { pullRequest { id \
             } } }' -f 'p[title]=Release 2.1.0'",
            // gh sends a query from `-F` even when a later one comes from `-f`.
            &format!("gh api graphql {} {read}", post.replacen("-f", "-F", 1)),
            &format!("gh api graphql/ {post}"),
            &format!("gh api /graphql// {post}"),
            &format!("gh api 'graphql/?x=1' {post}"),
            &format!("gh api https://api.github.com/graphql/ {post}"),
            &format!("gh api \"$ENDPOINT\" {post}"),
        ],
    );
    desk.allows(&[
        &format!("gh api graphql/ {read}"),
        &format!("gh api graphql {read} -f owner=\"$OWNER\" -F number=\"$PR\""),
        &format!("{} -f 'req[body]=Thanks'", whole("input: $req")),
        &noted("# input: $req\n input: {id: 3}"),
        &noted("a: \"x\" # input: $req\n input: {id: 3}"),
        "gh api graphql -f query='mutation($threadId: ID!) { resolveReviewThread(input: {threadId: $threadId}) { thread { \
         isResolved } } }' -f threadId=\"$T\"",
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

#[test]
fn unquoted_gh_api_options_on_non_discussion_endpoints_are_refused() {
    let desk = Desk::new();
    desk.refuses(
        "computed by the shell",
        &[
            "gh api -H $HDR user",
            "gh api -X GET -H $HDR user",
            "gh api -X $METHOD user",
            "gh api -q $QUERY user",
            "gh api --header=$HDR user",
            "gh api -H $HDR repos/o/r/labels",
        ],
    );
    desk.allows(&[
        "gh api -H \"$AUTH\" user",
        "gh api -X POST repos/o/r/git/refs -f ref=refs/heads/v2.1.0 -f sha=\"$SHA\"",
        "gh api repos/o/r/labels -f name=\"$NAME\"",
    ]);
}

#[test]
fn piped_double_bracket_redirection_is_caught_as_a_concurrent_write() {
    let desk = Desk::with_claims();
    desk.refuses(
        "the same command can still change the body",
        &["gh pr comment 3 --body-file {B} | [[ 1 == 1 ]] > {B}"],
    );
    desk.allows(&["gh pr comment 3 --body-file {B}; [[ 1 == 1 ]] > {B}"]);
}

#[test]
fn unquoted_gh_api_refusal_tells_agent_to_quote_without_claims_for_reads() {
    let desk = Desk::new();
    // Whole sentences, because single words survive an edit that reverses the advice.
    let quoting = [
        "a part of the call is computed by the shell and can add a flag, so the hook can't read it.",
        "Write each option out: a switch such as `--silent` without a value, and any other option with its value as a \
         separate word: `--header \"$VALUE\"`.",
        "Put double quotes around the endpoint, a header value or any other value that holds a variable, a command \
         substitution, `*`, `?`, `[` or `{a,b}`.",
        "Inside the quotes, use only `$NAME`, `${NAME}` or `$(command)`.",
        "For any other expansion, such as `$1`, `${NAME:-x}`, `${NAME%.git}` or `$((N + 1))`, set a plain variable \
         first, and one more for each command substitution or `$((...))` inside it: `D=$(git rev-parse HEAD); \
         N=${SHA:-$D}; gh api \"repos/o/r/commits/$N\"`.",
    ];
    let claims_guide = ["claims.md", "check-claims", ".claims", "--body-file"];
    desk.refuses_matching(
        &quoting,
        &[
            "claims.md",
            "check-claims",
            ".claims",
            "--body-file",
            "$REPO",
            "$HDR",
            "$Q",
            "rulesets",
        ],
        &[
            "gh api repos/o/$REPO/rulesets",
            "gh api -H $HDR user",
            "gh api -X GET -H $HDR user",
            "gh api -X GET search/issues -f q=$Q",
            "gh api graphql -X GET -H $HDR",
            "gh api graphql -f query='query($id: ID!) { node(id: $id) { id } }' -f id=$ID",
            "gh api --header=\"Accept: $HDR\" user",
            "gh api $FLAGS user",
            "gh api \"$FLAGS\" user",
            "gh api repos/o/r/rulesets?per_page=100",
            "gh api user --jq .[].id",
            "gh api repos/o/$(basename x)/rulesets",
            "gh api user --jq {login,id}",
            "gh api \"repos/o/r/pulls/$1\"",
            "gh api \"repos/o/${X:-r}/rulesets\"",
            "gh api \"repos/o/${X%.git}/rulesets\"",
            "gh api \"repos/o/r/pulls/${PRS[0]}\"",
            "gh api \"repos/o/r/pulls/$((P + 1))\"",
            "gh api -X GET \"repos/o/r/commits/${SHA:-$(git rev-parse HEAD)}\"",
            "gh api -X GET \"repos/o/r/pulls/${PRS[$((I + 1))]}\"",
            "gh api -X GET \"repos/o/r/commits/${SHA:-`git rev-parse HEAD`}\"",
        ],
    );
    // The same calls pass once they follow the advice.
    desk.allows(&[
        "gh api \"repos/o/$REPO/rulesets\"",
        "gh api -H \"$HDR\" user",
        "gh api -X GET search/issues -f \"q=$Q\"",
        "gh api graphql -f query='query($id: ID!) { node(id: $id) { id } }' -f \"id=$ID\"",
        "gh api --header \"Accept: $HDR\" user",
        "gh api --paginate --jq .login user",
        "gh api \"repos/o/r/rulesets?per_page=100\"",
        "gh api user --jq \".[].id\"",
        "gh api \"repos/o/$(basename x)/rulesets\"",
        "gh api user --jq \"{login,id}\"",
        "N=$1; gh api \"repos/o/r/pulls/$N\"",
        "gh api \"repos/o/${X}/rulesets\"",
        "N=${X:-r}; gh api \"repos/o/$N/rulesets\"",
        "N=${X%.git}; gh api \"repos/o/$N/rulesets\"",
        "N=${PRS[0]}; gh api \"repos/o/r/pulls/$N\"",
        "N=$((P + 1)); gh api \"repos/o/r/pulls/$N\"",
        "D=$(git rev-parse HEAD); N=${SHA:-$D}; gh api -X GET \"repos/o/r/commits/$N\"",
        "M=$((I + 1)); N=${PRS[$M]}; gh api -X GET \"repos/o/r/pulls/$N\"",
    ]);
    let mut write_wants = Vec::from(quoting);
    write_wants.extend(claims_guide);
    desk.refuses_matching(
        &write_wants,
        &["$REPO", "$METHOD", "$FILE", "$ID"],
        &[
            "gh api repos/$REPO/issues/3/comments -f body='Thanks'",
            "gh api -X $METHOD repos/o/r/issues/3/comments",
            "gh api repos/o/r/issues/3/comments --input $FILE",
            "gh api -X PATCH repos/$REPO/issues/3",
            "gh api graphql -f query='mutation($id: ID!) { addComment(input: {subjectId: $id, body: \"Thanks\"}) { id } }' \
             -f id=$ID",
        ],
    );
}

#[test]
fn other_gh_refusals_keep_their_wording_and_the_claims_guide() {
    let desk = Desk::new();
    desk.refuses_matching(
        &["literal path", "check-claims"],
        &["double quotes"],
        &["gh api repos/o/r/issues --input \"$FILE\""],
    );
    desk.refuses_matching(
        &["computed by the shell", "check-claims"],
        &["double quotes"],
        &[
            "gh api repos/o/r/issues/3/comments -f body=\"$BODY\"",
            "gh api graphql -f query=\"$QUERY\"",
        ],
    );
    // No query, so nothing shows a write, but every word is readable: the guide stays.
    desk.refuses_matching(
        &["Claims gate", "check-claims"],
        &["double quotes"],
        &["gh api graphql"],
    );
    // A post that the hook can't read at all, and one in a script that only the shell knows.
    desk.refuses_matching(
        &["Run the post alone", "check-claims"],
        &["double quotes"],
        &[
            "gh pr comment 3 --body 'Thanks",
            "eval \"$PREFIX gh pr comment 3 --body Thanks\"",
        ],
    );
}

#[test]
fn gh_api_allow_escape_sequences_works_like_other_switches() {
    let desk = Desk::new();
    desk.allows(&[
        "gh api --allow-escape-sequences user",
        "gh api --allow-escape-sequences=true user",
        "gh api --allow-escape-sequences=false user",
        "gh api user --allow-escape-sequences",
        // Before `api` too, like `gh --silent=true api user`.
        "gh --allow-escape-sequences=true api user",
        "gh api graphql --allow-escape-sequences -f query='query { viewer { login } }'",
        "gh api --allow-escape-sequences repos/o/r/issues/1/comments -f body='Thanks'",
    ]);
    // In a write, the switch never consumes the next flag, and the claims steps stay.
    desk.refuses_matching(
        &["version `2.1.0`", "check-claims", ".claims"],
        &[],
        &[
            "gh api --allow-escape-sequences -f body='Ships 2.1.0' repos/o/r/issues/1/comments",
            "gh api --allow-escape-sequences=true -f body='Ships 2.1.0' repos/o/r/issues/1/comments",
            "gh api --allow-escape-sequences=false -f body='Ships 2.1.0' repos/o/r/issues/1/comments",
            "gh api repos/o/r/issues/1/comments --allow-escape-sequences -f body='Ships 2.1.0'",
            "gh api --allow-escape-sequences user; gh api repos/o/r/issues/1/comments -f body='Ships 2.1.0'",
            "gh --allow-escape-sequences=true api repos/o/r/issues/1/comments -f body='Ships 2.1.0'",
        ],
    );
    desk.refuses_matching(
        &["claims file is missing", "check-claims"],
        &[],
        &["gh api --allow-escape-sequences -F body=@{B} repos/o/r/issues/1/comments"],
    );
    // A computed value on the switch keeps the shell-expansion refusal.
    desk.refuses_matching(
        &["computed by the shell", "double quotes"],
        &["check-claims", ".claims", "doesn't know an option"],
        &[
            "gh api --allow-escape-sequences=$S user",
            "gh api --allow-escape-sequences=\"$S\" user",
            // The value can hold `api` and a body, as in `true api -f body=x -p`.
            "gh --allow-escape-sequences=$S api user",
            "gh api --silent=$S user",
        ],
    );
    desk.refuses_matching(
        &["computed by the shell", "double quotes", "check-claims"],
        &["doesn't know an option"],
        &["gh api --allow-escape-sequences=$S repos/o/r/issues/1/comments -f body='Thanks'"],
    );
    desk.claim(CLAIMS);
    desk.allows(&["gh api --allow-escape-sequences -F body=@{B} repos/o/r/issues/1/comments"]);
}

#[test]
fn gh_api_unknown_option_gets_its_own_refusal_without_claims_steps() {
    let desk = Desk::new();
    let expected = "Claims gate refused `gh api`:\n\
        - the hook doesn't know an option of this call, or how it is written. \
        If its name is misspelled, correct it. Otherwise leave the option out, even when `gh api --help` lists it, \
        because a newer `gh` can have options that the hook doesn't know. Give a switch its value \
        in the long form: `--include=true`, not `-i=true`.";
    desk.allows(&["gh api --include=true user"]);
    assert!(!expected.to_ascii_lowercase().contains("quote"));
    assert!(!expected.contains(".claims"));

    let unknown_calls = [
        // Definition of Done calls.
        "gh api --new-option user repos/o/r/issues/1/comments -f body=hi",
        "gh api --new-option graphql repos/o/r/issues/1/comments -f query='{ a }' -f body=hi",
        // Same calls with --method GET.
        "gh api --new-option --method GET user repos/o/r/issues/1/comments -f body=hi",
        "gh api --new-option --method GET graphql repos/o/r/issues/1/comments -f query='{ a }' -f body=hi",
        "gh api --method GET --new-option user",
        // Unknown option after the endpoint.
        "gh api user --new-option repos/o/r/issues/1/comments -f body=hi",
        "gh api graphql --new-option repos/o/r/issues/1/comments -f query='{ a }' -f body=hi",
        "gh api user --new-option",
        "gh api repos/o/r/issues/1/comments -f body=hi --new-option",
        // GraphQL calls with an unknown option.
        "gh api --new-option graphql -f query='query { viewer { login } }'",
        "gh api graphql --new-option -f query='query { viewer { login } }'",
        "gh api graphql --new-option -f query='mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { id } }'",
        "gh api --new-option graphql",
        // Other unknown plain forms, including short-switch `=` and prefix lookalike.
        "gh api --new-option user",
        "gh api --new-option=1 user",
        "gh api --allow-escape-sequences-extra user",
        "gh api -z user",
        "gh api -iz user",
        "gh api -i=true user",
        "gh api -i=false user",
        "gh api -i=true repos/o/r/issues/1/comments -f body='Ships 2.1.0'",
        "gh api -i=true graphql -f query='query { viewer { login } }'",
        "gh api -h=false user",
        // Both an unknown plain option and a computed word: the new message wins.
        "gh api --new-option repos/o/$REPO/rulesets",
        "gh api --new-option -H $HDR user",
        "gh api -H $HDR --new-option user",
        "gh api --$NAME --new-option user",
        "gh api --new-option --$NAME user",
        "gh api --new-option $ARGS",
        "gh api --new-option repos/$REPO/issues/1/comments -f body='Thanks'",
        "gh api graphql --new-option -f query=\"$QUERY\"",
    ];
    for command in unknown_calls {
        let denial = desk.denial(command);
        assert_eq!(denial, expected, "{command}");
    }

    // Computed options and unknown options before `api` keep the shell-expansion refusal.
    desk.refuses_matching(
        &["computed by the shell", "double quotes"],
        &["doesn't know an option", "check-claims", ".claims"],
        &[
            "gh api --$NAME user",
            "gh api \"--$NAME\" user",
            "gh api --new-option=$X user",
            "gh api --new-option=\"$X\" user",
            "gh api -i$X user",
            "gh api \"-i$X\" user",
            "gh api -i=$X user",
            "gh --new-option api user",
            "gh -z api user",
            "gh -i=true api user",
        ],
    );
    desk.refuses_matching(
        &["computed by the shell", "double quotes", "check-claims"],
        &["doesn't know an option"],
        &[
            "gh api --new-option=$X repos/o/r/issues/1/comments -f body='Thanks'",
            "gh --new-option api repos/o/r/issues/1/comments -f body='Thanks'",
        ],
    );
}

#[test]
fn a_computed_endpoint_with_a_query_field_checks_rest_text() {
    let desk = Desk::new();
    desk.world
        .write("read.graphql", "query { viewer { login } }\n");
    desk.world
        .write_json("facts.json", &json!({"body": "Fixed in 2.1.0"}));
    desk.world
        .write_json("plain.json", &json!({"body": "Thanks"}));

    let targets = [
        "gh api \"repos/$R/issues/3/comments\" -f query='{ a }'",
        "gh api -X PATCH \"repos/$R/issues/3\" -f query='{ a }'",
        "gh api \"$ENDPOINT\" -f query='{ a }'",
        "gh api \"$X/graphql\" -f query='{ a }'",
    ];

    // Each of the four calls with a read-only query and a body stating a fact is refused.
    for target in targets {
        desk.refuses_matching(
            &["version `2.1.0`", "check-claims"],
            &["the GraphQL query is computed"],
            &[&format!("{target} -f body='Fixed in 2.1.0'")],
        );
        desk.refuses(
            "claims file is missing",
            &[&format!("{target} -F body=@{{B}}")],
        );
        desk.refuses(
            "a title or body field is computed by the shell",
            &[&format!("{target} -f body=\"$BODY\"")],
        );
        // The same call with a body that states no fact passes.
        desk.allows(&[&format!("{target} -f body='Thanks'")]);
    }

    // A GraphQL read with a computed endpoint and only ID or owner fields passes, literal or computed.
    desk.allows(&[
        "gh api \"$ENDPOINT\" -f query='query($owner: String!, $id: ID!) { node(id: $id) { id } }' \
         -f owner=octo -f id=x",
        "gh api \"$ENDPOINT\" -f query='query($owner: String!, $id: ID!) { node(id: $id) { id } }' \
         -f owner=\"$OWNER\" -f id=\"$ID\"",
        "gh api \"$ENDPOINT\" -f query='query($owner: String!, $number: Int!) { repository(owner: $owner, name: \"r\") { \
         issue(number: $number) { id } } }' -f owner=\"$OWNER\" -F number=\"$PR\"",
        "gh api \"$X/graphql\" -f query='query($owner: String!, $id: ID!) { node(id: $id) { id } }' \
         -f owner=octo -f id=x",
        "gh api \"$X/graphql\" -f query='query($owner: String!, $id: ID!) { node(id: $id) { id } }' \
         -f owner=\"$OWNER\" -f id=\"$ID\"",
    ]);

    // A call with no endpoint counts too, because `xargs` can add one.
    desk.refuses(
        "version `2.1.0`",
        &["gh api -f query='{ a }' -f body='Fixed in 2.1.0'"],
    );

    // The literal graphql endpoint keeps today's answer, including forms that enter Gate::api.
    desk.allows(&[
        "gh api graphql -f query='query { viewer { login } }' -f body='Fixed in 2.1.0'",
        "gh api graphql -F query=@'{H}/read.graphql' -f body='Fixed in 2.1.0'",
        "gh api graphql/ -f query='query { viewer { login } }' -f body='Fixed in 2.1.0'",
    ]);

    // `--input` beside a `query` field on a computed endpoint reads the input file and checks facts.
    desk.refuses(
        "claims file is missing",
        &[
            "gh api \"repos/$R/issues/3/comments\" --input '{H}/facts.json' -f query='{ a }'",
            "gh api \"$ENDPOINT\" --input '{H}/facts.json' -f query='{ a }'",
            "gh api \"$X/graphql\" --input '{H}/facts.json' -f query='{ a }'",
        ],
    );
    desk.refuses(
        "version `2.1.0`",
        &[
            "gh api \"repos/$R/issues/3/comments\" --input '{H}/plain.json' -f query='{ a }' -f body='Fixed in 2.1.0'",
        ],
    );
    desk.allows(&[
        "gh api \"repos/$R/issues/3/comments\" --input '{H}/plain.json' -f query='{ a }'",
    ]);

    // With valid claims beside the body file or input file, each of the four calls passes.
    desk.claim(CLAIMS);
    desk.world.write("facts.json.claims", CLAIMS);
    for target in targets {
        desk.allows(&[&format!("{target} -F body=@{{B}}")]);
    }
    desk.allows(&[
        "gh api \"repos/$R/issues/3/comments\" --input '{H}/facts.json' -f query='{ a }'",
    ]);
}

#[test]
fn a_graphql_read_refused_as_a_rest_post_names_the_literal_endpoint() {
    let desk = Desk::new();
    let way_out = "write the endpoint as `graphql`, and name another server with `--hostname`";
    let read = "-f query='query($title: String!) { search(query: $title, type: ISSUE, first: 1) { issueCount } }' \
                -f title=\"$T\"";
    desk.refuses(way_out, &[&format!("gh api \"$API/graphql\" {read}")]);
    // Following the advice works.
    desk.allows(&[
        &format!("gh api graphql {read}"),
        &format!("gh api graphql --hostname \"$HOST\" {read}"),
    ]);
    // A reason of the GraphQL check, and a call without a query, keep their text.
    desk.refuses_matching(
        &["2.1.0"],
        &[way_out],
        &[
            "gh api \"$API/graphql\" -f query='mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { \
             id } }'",
            "gh api \"repos/$R/issues/3/comments\" -f body='Fixed in 2.1.0'",
        ],
    );
}

#[test]
fn a_computed_endpoint_with_a_query_field_runs_graphql_first() {
    let desk = Desk::new();
    desk.world.write(
        "change.graphql",
        "mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { id } }\n",
    );
    desk.refuses(
        "version `2.1.0`",
        &["gh api \"$ENDPOINT\" -F query=@'{H}/change.graphql'"],
    );

    // A mutation that states a fact to repos/$R/issues keeps today's GraphQL refusal.
    desk.refuses_matching(
        &["version `2.1.0`", "check-claims"],
        &[],
        &[
            "gh api \"repos/$R/issues\" -f query='mutation { addComment(input: {subjectId: \"x\", body: \"in 2.1.0\"}) { \
             id } }'",
        ],
    );

    // When both checks refuse, only the GraphQL reason is returned.
    desk.refuses_matching(
        &["the GraphQL query is computed by the shell", "check-claims"],
        &["2.1.0"],
        &[
            "gh api \"repos/$R/issues/3/comments\" -f query=\"$QUERY\" -f body='Fixed in 2.1.0'",
            "gh api \"$X/graphql\" -f query=\"$QUERY\" -f body='Fixed in 2.1.0'",
        ],
    );
    desk.refuses_matching(
        &["version `2.1.0`", "check-claims"],
        &["claims file is missing"],
        &[
            "gh api \"repos/$R/issues/3/comments\" -f query='mutation { addComment(input: {subjectId: \"x\", body: \"in \
             2.1.0\"}) { id } }' -F body=@{B}",
        ],
    );
    desk.refuses_matching(
        &["a GraphQL field is computed by the shell", "check-claims"],
        &["2.1.0"],
        &[
            "gh api \"repos/$R/issues/3/comments\" -f query='mutation($b: String!) { addComment(input: {subjectId: \"x\", \
             body: $b}) { id } }' -f b=\"$B\" -f body='Fixed in 2.1.0'",
        ],
    );
}

#[test]
fn words_before_the_gh_command_match_the_command_first_answer() {
    let desk = Desk::new();
    let why = [
        (
            "gh --body 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh --body='Fixed in 2.1.0' issue comment 1",
            "gh issue comment 1 --body='Fixed in 2.1.0'",
        ),
        (
            "gh -b 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment 1 -b 'Fixed in 2.1.0'",
        ),
        (
            "gh issue --body 'Fixed in 2.1.0' comment 1",
            "gh issue comment 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh issue --body='Fixed in 2.1.0' comment 1",
            "gh issue comment 1 --body='Fixed in 2.1.0'",
        ),
        (
            "gh issue -b 'Fixed in 2.1.0' comment 1",
            "gh issue comment 1 -b 'Fixed in 2.1.0'",
        ),
        (
            "gh --silent repos/o/r/issues/1/comments api -f body='Fixed in 2.1.0'",
            "gh api --silent repos/o/r/issues/1/comments -f body='Fixed in 2.1.0'",
        ),
        (
            "gh '' pr comment --body 'Fixed in 2.1.0'",
            "gh pr comment '' --body 'Fixed in 2.1.0'",
        ),
        (
            "gh $REPO_FLAG issue comment 1 --body 'Fixed in 2.1.0'",
            "gh issue comment $REPO_FLAG 1 --body 'Fixed in 2.1.0'",
        ),
    ];
    for (before, first) in why {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }
}

#[test]
fn safe_bodies_and_claimed_body_files_before_the_command_match_command_first() {
    let desk = Desk::new();
    // With a body that states no fact, each form gives the answer of its command-first form.
    for (before, first) in [
        (
            "gh --body 'Thanks' issue comment 1",
            "gh issue comment 1 --body 'Thanks'",
        ),
        (
            "gh --body='Thanks' issue comment 1",
            "gh issue comment 1 --body='Thanks'",
        ),
        (
            "gh -b 'Thanks' issue comment 1",
            "gh issue comment 1 -b 'Thanks'",
        ),
        (
            "gh issue --body 'Thanks' comment 1",
            "gh issue comment 1 --body 'Thanks'",
        ),
        (
            "gh issue --body='Thanks' comment 1",
            "gh issue comment 1 --body='Thanks'",
        ),
        (
            "gh issue -b 'Thanks' comment 1",
            "gh issue comment 1 -b 'Thanks'",
        ),
        (
            "gh --silent repos/o/r/issues/1/comments api -f body='Thanks'",
            "gh api --silent repos/o/r/issues/1/comments -f body='Thanks'",
        ),
        (
            "gh '' pr comment --body 'Thanks'",
            "gh pr comment '' --body 'Thanks'",
        ),
        (
            "gh $REPO_FLAG issue comment 1 --body 'Thanks'",
            "gh issue comment $REPO_FLAG 1 --body 'Thanks'",
        ),
    ] {
        assert_eq!(desk.denial(before), desk.denial(first), "{before}");
    }

    // With a body file, missing claims are refused and valid claims match the command-first form.
    let body_forms = [
        (
            "gh --body-file {B} issue comment 1",
            "gh issue comment 1 --body-file {B}",
        ),
        (
            "gh --body-file={B} issue comment 1",
            "gh issue comment 1 --body-file={B}",
        ),
        ("gh -F {B} issue comment 1", "gh issue comment 1 -F {B}"),
        (
            "gh issue --body-file {B} comment 1",
            "gh issue comment 1 --body-file {B}",
        ),
        (
            "gh issue --body-file={B} comment 1",
            "gh issue comment 1 --body-file={B}",
        ),
        ("gh issue -F {B} comment 1", "gh issue comment 1 -F {B}"),
        (
            "gh --silent repos/o/r/issues/1/comments api -F body=@{B}",
            "gh api --silent repos/o/r/issues/1/comments -F body=@{B}",
        ),
        (
            "gh '' pr comment --body-file {B}",
            "gh pr comment '' --body-file {B}",
        ),
        (
            "gh $REPO_FLAG issue comment 1 --body-file {B}",
            "gh issue comment $REPO_FLAG 1 --body-file {B}",
        ),
    ];
    for (before, first) in body_forms {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "no claims: {before}");
    }
    let with_claims = Desk::with_claims();
    for (before, first) in body_forms {
        assert_eq!(
            with_claims.denial(before),
            with_claims.denial(first),
            "with claims: {before}"
        );
    }
}

#[test]
fn requirement_refusals_and_reads_before_the_command() {
    let desk = Desk::new();
    desk.world
        .write_json("read.json", &json!({"query": "{viewer{login}}"}));

    // Today's refusals stay refused with their existing reason (Requirement 2).
    desk.refuses_matching(
        &[
            "Claims gate refused `gh issue create`",
            "computed by the shell",
        ],
        &[],
        &["gh issue --label new list --limit \"$N\""],
    );
    desk.refuses_matching(
        &[
            "Claims gate refused `gh api`",
            "version `2.1.0`",
            "check-claims",
        ],
        &[],
        &["gh --paginate api repos/o/r/issues/1/comments -f body='Fixed in 2.1.0'"],
    );

    // Computed words and splitting values named in Requirements 4 and 5 match command-first.
    for (before, first) in [
        ("gh $X api user", "gh api user $X"),
        (
            "gh -R\"$R\" o/r issue comment 1 --body 'Fixed in 2.1.0'",
            "gh issue comment -R\"$R\" o/r 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -b\"$B\" 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment -b\"$B\" 'Fixed in 2.1.0' 1",
        ),
        (
            "gh --body $B 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --body $B 'Fixed in 2.1.0' 1",
        ),
        (
            "gh --body \"$@\" 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --body \"$@\" 'Fixed in 2.1.0' 1",
        ),
        (
            "gh --body \"${A[@]}\" 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --body \"${A[@]}\" 'Fixed in 2.1.0' 1",
        ),
        (
            "gh $X 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment $X 'Fixed in 2.1.0' 1",
        ),
    ] {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }

    // The reads listed in the issue stay allowed.
    desk.allows(&[
        "gh --json title pr view 1",
        "gh -X GET api search/issues -f q=fix",
        "gh --jq .data api graphql --input '{H}/read.json'",
        "gh $REPO_FLAG pr view 1",
        "gh issue --label new list",
        "gh \"$@\"",
        "gh --jq \"$J\" api repos/o/r/issues/1",
        "gh --silent graphql api -f query='{viewer{login}}'",
        "gh -i repos/o/r/issues/1 api",
        "gh --paginate repos/o/r/issues api",
    ]);
}

#[test]
fn edge_forms_and_reading_limit_before_the_gh_command() {
    let desk = Desk::new();

    // An option with an empty value.
    desk.allows(&[
        "gh --body '' issue comment 1",
        "gh --body='' issue comment 1",
        "gh --body='' 'Fixed in 2.1.0' issue comment 1",
    ]);
    for (before, first) in [
        (
            "gh --body '' --body 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --body '' --body 'Fixed in 2.1.0' 1",
        ),
        (
            "gh --title '' --body 'Fixed in 2.1.0' issue create",
            "gh issue create --title '' --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -b'' 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment -b 'Fixed in 2.1.0' 1",
        ),
    ] {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }

    // `--` in front of the command stops command lookup, except when it is an option's value or today's `api` refusal.
    desk.allows(&[
        "gh -- issue comment 1 --body 'Fixed in 2.1.0'",
        "gh issue -- comment 1 --body 'Fixed in 2.1.0'",
    ]);
    assert_eq!(
        desk.denial("gh --body -- issue comment 1 --body 'Fixed in 2.1.0'"),
        desk.denial("gh issue comment --body -- 1 --body 'Fixed in 2.1.0'"),
    );
    desk.refuses_matching(
        &["Claims gate refused `gh api`", "computed by the shell"],
        &[],
        &["gh -- api repos/o/r/issues/1/comments -f body='Fixed in 2.1.0'"],
    );

    // `--help` never takes the next word; `--version` leaves it in front of the first word and takes it before the second.
    desk.allows(&[
        "gh --help issue comment 1 --body 'Fixed in 2.1.0'",
        "gh issue --help comment 1 --body 'Fixed in 2.1.0'",
        "gh --body 'Fixed in 2.1.0' issue --help comment 1",
        "gh --body 'Fixed in 2.1.0' issue comment 1 --help",
        "gh --version x issue comment 1 --body 'Fixed in 2.1.0'",
    ]);
    for (before, first) in [
        (
            "gh --body 'Fixed in 2.1.0' --help issue comment 1 --help=false",
            "gh issue comment --body 'Fixed in 2.1.0' --help 1 --help=false",
        ),
        (
            "gh issue --body 'Fixed in 2.1.0' --help comment 1 --help=false",
            "gh issue comment --body 'Fixed in 2.1.0' --help 1 --help=false",
        ),
        (
            "gh --version --body 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --version --body 'Fixed in 2.1.0' 1",
        ),
        (
            "gh issue --version x comment 1 --body 'Fixed in 2.1.0'",
            "gh issue comment --version x 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -cb --version pr 1 review --body 'Fixed in 2.1.0'",
            "gh pr review -cb --version 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -cb \"$X\" pr 1 review --body 'Fixed in 2.1.0'",
            "gh pr review -cb \"$X\" 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -cb $X pr 1 review --body 'Fixed in 2.1.0'",
            "gh pr review -cb $X 1 --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -cb --version -c review pr 1 --body 'Fixed in 2.1.0'",
            "gh pr review -cb --version -c 1 --body 'Fixed in 2.1.0'",
        ),
    ] {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }
    desk.allows(&["gh -cb --version pr 1 review --body 'Thanks'"]);
    desk.refuses(
        "version `2.1.0`",
        &["gh issue --version comment 1 --body 'Fixed in 2.1.0'"],
    );
}

#[test]
fn computed_option_name_before_the_gh_command_is_refused() {
    let desk = Desk::new();

    // A `--name=...` word whose `=` sits inside a shell substitution is not a literal option name,
    // while a literal long option with a computed value stays allowed for reads.
    desk.allows(&["gh --repo=\"$REPO\" issue list"]);
    let expected = desk.denial("gh issue comment \"--$(x=body; echo $x)\" 'Fixed in 2.1.0' 1");
    assert_ne!(expected, "");
    for (before, first) in [
        (
            "gh \"--$(x=body; echo $x)\" 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment \"--$(x=body; echo $x)\" 'Fixed in 2.1.0' 1",
        ),
        (
            "gh \"--`x=body; printf body`\" 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment \"--`x=body; printf body`\" 'Fixed in 2.1.0' 1",
        ),
    ] {
        assert_eq!(desk.denial(first), expected, "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }
}

#[test]
fn lone_dash_and_attached_short_options_before_the_gh_command() {
    let desk = Desk::new();

    // A lone `-` is skipped without taking the next word.
    desk.allows(&["gh - pr comment --body 'Thanks'"]);
    for (before, first) in [
        (
            "gh - pr comment --body 'Fixed in 2.1.0'",
            "gh pr comment - --body 'Fixed in 2.1.0'",
        ),
        (
            "gh pr - comment --body 'Fixed in 2.1.0'",
            "gh pr comment - --body 'Fixed in 2.1.0'",
        ),
        (
            "gh -F - issue comment 1 <<< 'Fixed in 2.1.0'",
            "gh issue comment -F - 1 <<< 'Fixed in 2.1.0'",
        ),
        (
            "gh --title T --label - --body 'Fixed in 2.1.0' issue create",
            "gh issue create --title T --label - --body 'Fixed in 2.1.0'",
        ),
    ] {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }

    // A single letter with an attached value, plain and computed.
    desk.allows(&[
        "gh -Ro/r --body 'Thanks' issue comment 1",
        "gh --repo=\"$R\" issue comment 1 --body 'Thanks'",
    ]);
    for (before, first) in [
        (
            "gh -b'Fixed in 2.1.0' issue comment 1",
            "gh issue comment -b'Fixed in 2.1.0' 1",
        ),
        (
            "gh -b='Fixed in 2.1.0' issue comment 1",
            "gh issue comment -b='Fixed in 2.1.0' 1",
        ),
        (
            "gh -cb'Fixed in 2.1.0' pr review 1",
            "gh pr review -cb'Fixed in 2.1.0' 1",
        ),
        (
            "gh -Ro/r --body 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment -Ro/r --body 'Fixed in 2.1.0' 1",
        ),
        (
            "gh -i\"$X\" repos/o/r/issues/1/comments api -f body='Fixed in 2.1.0'",
            "gh api -i\"$X\" repos/o/r/issues/1/comments -f body='Fixed in 2.1.0'",
        ),
        (
            "gh -f\"$X\" body='Fixed in 2.1.0' api repos/o/r/issues/1/comments",
            "gh api -f\"$X\" body='Fixed in 2.1.0' repos/o/r/issues/1/comments",
        ),
        (
            "gh --body \"$B\" issue comment 1",
            "gh issue comment --body \"$B\" 1",
        ),
        (
            "gh --body=$X 'Fixed in 2.1.0' issue comment 1",
            "gh issue comment --body=$X 'Fixed in 2.1.0' 1",
        ),
    ] {
        let expected = desk.denial(first);
        assert!(!expected.is_empty(), "{first}");
        assert_eq!(desk.denial(before), expected, "{before}");
    }
    // Today's hook already refuses `--body="$B"` before the command as an unsure flag (Requirement 2).
    desk.refuses(
        "a word of the call is computed by the shell",
        &["gh --body=\"$B\" issue comment 1"],
    );
}

#[test]
fn reading_limit_counts_only_gh_command_words() {
    let desk = Desk::new();

    // Non-command plain words do not trigger the reading limit; hostile neighbours stay refused.
    let non_commands = (1..=9)
        .map(|i| format!("$A{i} w{i}"))
        .collect::<Vec<_>>()
        .join(" ");
    let helm_set = (1..=9)
        .map(|i| format!("--set key{i} \"$V{i}\""))
        .collect::<Vec<_>>()
        .join(" ");
    desk.allows(&[
        &format!("gh {non_commands}"),
        &format!("gh {non_commands} issue list"),
        &format!("\"$BIN\" {helm_set} deploy"),
    ]);
    desk.refuses(
        "computed by the shell",
        &[
            &format!("gh {non_commands} issue comment 1 --body 'Fixed in 2.1.0'"),
            &format!("\"$BIN\" {helm_set} issue comment 1 --body 'Fixed in 2.1.0'"),
        ],
    );
    desk.refuses(
        "version `2.1.0`",
        &[&format!(
            "\"$BIN\" {helm_set} deploy; gh issue comment 1 --body 'Fixed in 2.1.0'"
        )],
    );

    // Readings are bounded when parsed `gh` command words repeat past the limit.
    let over_posts = (1..=6)
        .map(|i| format!("$A{i} issue $B{i} comment"))
        .collect::<Vec<_>>()
        .join(" ");
    desk.refuses_matching(
        &["Claims gate refused", "subcommand first"],
        &["$A1", "check-claims"],
        &[
            &format!("gh {over_posts}"),
            &format!("gh {over_posts} 1 --body 'Fixed in 2.1.0'"),
        ],
    );
    let many_computed = (1..=30)
        .map(|i| format!("$A{i}"))
        .collect::<Vec<_>>()
        .join(" ");
    desk.refuses(
        "computed by the shell",
        &[&format!(
            "gh {many_computed} issue comment 1 --body 'Fixed in 2.1.0'"
        )],
    );

    // A call past the limit still keeps the first reading's refusal text before the limit text.
    let repeat_issue = std::iter::repeat_n("-R\"$A\" issue", 40)
        .collect::<Vec<_>>()
        .join(" ");
    desk.refuses_matching(
        &["can add a title, a body or a flag"],
        &["too many computed words"],
        &[&format!(
            "gh -R\"$A\" issue -R\"$A\" create {repeat_issue} -t T -b 'Fixed in 2.1.0'"
        )],
    );
}

#[test]
fn equal_parsed_readings_run_claims_checks_once_per_command() {
    let desk = Desk::with_claims();
    desk.world.write_json(
        "facts.json",
        &json!({"body": "Ships 2.1.0, set at src/lib.rs:2.\n"}),
    );
    desk.world.write("facts.json.claims", CLAIMS);

    let grep_calls = |calls: &[Call]| {
        calls
            .iter()
            .filter(|call| call.program() == "git" && call.args().iter().any(|arg| arg == "grep"))
            .count()
    };

    // Options before the command give readings that parse to the same post or differ only in a
    // flag such as `--title` or `--base`. Each command runs its CHECK once, not twice.
    for command in [
        "gh -R o/r pr create --title T --body-file {B}",
        "gh pr -R o/r create --title T --body-file {B}",
        "gh --repo o/r pr create --title T --body-file {B}",
        "gh -R \"$REPO\" pr comment 1 --body-file {B}",
        "gh -R o/r issue comment 1 --body-file {B}",
        "gh --title=T issue create --body-file {B}",
        "gh issue --title=T create --body-file {B}",
        "gh -tT issue create --body-file {B}",
        "gh --base=main pr create --title T --body-file {B}",
        "gh --version issue --title=T create --body-file {B}",
        "gh --method POST api repos/o/r/issues/1/comments -F body=@{B}",
        "gh --method POST api repos/o/r/issues --input '{H}/facts.json'",
        // The GraphQL check and the REST check both read the body file of one call.
        "gh api \"repos/$R/issues/3/comments\" -f query='mutation($body: String!) { addComment(input: {subjectId: \"x\", \
         body: $body}) { id } }' -F body=@{B}",
        "gh api -f query='mutation($body: String!) { addComment(input: {subjectId: \"x\", body: $body}) { id } }' \
         -F body=@{B}",
    ] {
        let (reply, calls) = desk.bash_mocked(command, 20);
        assert!(
            reply.stdout.is_empty() && reply.stderr.is_empty() && reply.code == 0,
            "{command}\n{reply:?}"
        );
        assert_eq!(grep_calls(&calls), 1, "{command}\n{calls:?}");
    }

    // A second command in the same line that repeats the post is still checked for itself.
    for command in [
        "gh -R o/r pr create --title T --body-file {B}; gh -R o/r pr create --title T --body-file {B}",
        "gh --title=T issue create --body-file {B}; gh --title=T issue create --body-file {B}",
        "gh --method POST api repos/o/r/issues/1/comments -F body=@{B}; gh --method POST api repos/o/r/issues/1/comments -F body=@{B}",
    ] {
        let (reply, calls) = desk.bash_mocked(command, 20);
        assert!(
            reply.stdout.is_empty() && reply.stderr.is_empty() && reply.code == 0,
            "{command}\n{reply:?}"
        );
        assert_eq!(grep_calls(&calls), 2, "{command}\n{calls:?}");
    }

    // A second reading whose title holds a fact without a claim is still refused even when its
    // CHECK already passed in the first reading.
    for command in [
        "gh --title='Fixed in 9.9.9' issue create --body-file {B}",
        "gh issue --title='Fixed in 9.9.9' create --body-file {B}",
        "gh -t'Fixed in 9.9.9' issue create --body-file {B}",
    ] {
        let (reply, calls) = desk.bash_mocked(command, 20);
        assert_eq!(grep_calls(&calls), 1, "{command}\n{calls:?}");
        assert!(
            reply.stdout.contains("uncovered version `9.9.9`"),
            "{command}\n{reply:?}"
        );
    }

    // Two readings of one command that differ in any part are both checked: here the first passes
    // the claims check and the reordered reading refuses `-R"$REPO"` as an unsure flag.
    let (reply, calls) = desk.bash_mocked("gh -R\"$REPO\" pr comment 1 --body-file {B}", 20);
    assert_eq!(grep_calls(&calls), 1, "{calls:?}");
    assert!(reply.stdout.contains("computed by the shell"), "{reply:?}");
}

#[test]
fn computed_program_name_refusals_explain_why_the_hook_reads_them_as_gh() {
    let desk = Desk::new();
    let note = "the shell computes the program's name or its path, so the hook reads the call as `gh`. \
        If the call runs another program, write its name or its whole path out to let the call pass.";
    let over_posts = (1..=6)
        .map(|i| format!("$A{i} issue $B{i} comment"))
        .collect::<Vec<_>>()
        .join(" ");

    // Refused `gh api` call: the added reason sits at the end, and writing the program name or
    // whole path out passes.
    for (command, hidden) in [
        ("\"$PYTHON\" -m pytest api", "$PYTHON"),
        ("\"$VENV/bin/python\" -m pytest api", "$VENV"),
    ] {
        let denial = desk.denial(command);
        assert!(
            denial.contains("the hook doesn't know an option"),
            "{command}\n{denial}"
        );
        assert!(
            denial.ends_with(&format!("\n- {note}")),
            "{command}\n{denial}"
        );
        assert!(
            !denial.contains(hidden) && !denial.contains("check-claims"),
            "{command}\n{denial}"
        );
    }
    desk.allows(&[
        "python3 -m pytest api",
        "pytest api",
        "/opt/venv/bin/python -m pytest api",
    ]);

    // Refused post: the added reason sits as the last reason before the claims guide.
    let post_denial = desk.denial("\"$GH\" issue comment 1 --body 'Fixed in 2.1.0'");
    let literal_post = desk.denial("gh issue comment 1 --body 'Fixed in 2.1.0'");
    assert!(
        post_denial.contains("version `2.1.0`") && post_denial.contains("check-claims"),
        "{post_denial}"
    );
    assert!(
        post_denial.contains(&format!("\n- {note}\nRun `sh ")),
        "{post_denial}"
    );
    assert!(!post_denial.contains("$GH"), "{post_denial}");
    assert!(!literal_post.contains(note), "{literal_post}");

    // Refused past the reading limit: the added reason sits at the end.
    let limit_denial = desk.denial(&format!("\"$BIN\" {over_posts}"));
    assert!(
        limit_denial.contains("too many computed words")
            && limit_denial.contains("subcommand first"),
        "{limit_denial}"
    );
    assert!(
        limit_denial.ends_with(&format!("\n- {note}")),
        "{limit_denial}"
    );
    assert!(
        !limit_denial.contains("$BIN") && !limit_denial.contains("check-claims"),
        "{limit_denial}"
    );

    // Refusals for a literal `gh` (including a full path or a variable with a literal value) omit the note.
    desk.refuses_matching(
        &["Claims gate refused"],
        &[note],
        &[
            "gh api --new-option user",
            "gh issue comment 1 --body 'Fixed in 2.1.0'",
            "/usr/bin/gh issue comment 1 --body 'Fixed in 2.1.0'",
            "G=gh; $G issue comment 1 --body 'Fixed in 2.1.0'",
            &format!("gh {over_posts}"),
        ],
    );
}

#[test]
fn each_body_file_of_one_call_runs_its_own_checks() {
    let desk = Desk::new();
    for name in ["a.md", "b.md"] {
        desk.world.write(name, "Ships 2.1.0.\n");
        // Unlike a search, `git cat-file` keeps the same arguments for each body file.
        desk.world.write(
            &format!("{name}.claims"),
            "CLAIM version 2.1.0 || CHECK git cat-file -e HEAD:src/lib.rs\n",
        );
    }
    let command = "gh api repos/o/r/pulls/1/reviews -F body=@'{H}/a.md' \
         -F 'comments[][path]=src/lib.rs' -F 'comments[][body]=@{H}/b.md'";
    // Two Git lookups come before each file's CHECK. The CHECK passes for the first file only.
    let (reply, _) = desk.bash_mocked_codes(command, &[0, 0, 0, 0, 0, 1]);
    assert!(reply.stdout.contains("did not pass: exit 1"), "{reply:?}");
}
