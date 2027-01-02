//! Runs the reminder in process, as a host would call it.
//!
//! `plugins/arch-skills/hooks/test_pre_pr_reminder.py` checks the docs-only rule and the committed program.

use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU32, Ordering};

use arch_skills_hook::Hook;
use byte_stack_core::proc::{EnvMap, Runner, current_env};
use serde_json::{Value, json};

static NEXT: AtomicU32 = AtomicU32::new(0);

/// A folder in no repository, so that each new pull request gets the reminder.
struct World {
    root: PathBuf,
    env: EnvMap,
}

impl World {
    fn new() -> Self {
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let root =
            std::env::temp_dir().join(format!("arch skills {}-{number}", std::process::id()));
        fs::create_dir(&root).expect("a new folder");
        let mut env = current_env();
        env.insert("PLUGIN_DATA".into(), root.join("data").into());
        Self { root, env }
    }

    fn run(&self, event: &Value) -> String {
        Hook::new(Runner::native(), self.env.clone()).run(event.to_string().as_bytes())
    }

    fn claude_reminds(&self, command: &str) -> bool {
        let answer = self.run(&json!({
            "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": self.root,
            "tool_input": {"command": command},
        }));
        assert!(!answer.contains("permissionDecision"), "{answer}");
        answer.contains("pr-erosion-check")
    }

    fn antigravity(&self, conversation: &str, tool: &str, args: &Value) -> Value {
        let answer = self.run(&json!({
            "hookEventName": "PreToolUse", "conversationId": conversation, "cwd": self.root,
            "toolCall": {"name": tool, "args": args},
        }));
        serde_json::from_str(&answer).expect("JSON")
    }
}

impl Drop for World {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

#[test]
fn each_way_to_open_a_pull_request_gets_the_reminder() {
    let world = World::new();
    for command in [
        "gh pr create --title t",
        "gh pr new --title t",
        "timeout 60 gh pr new",
        "env -u X gh pr create",
        "sh -c 'cd sub && gh pr create'",
        "true && { GH_TOKEN=x gh pr create; }",
        "url=$(gh pr create --title t)",
        "gh pr create --dry-run=false",
        "gh pr create \"$OTHER\"; $UNKNOWN",
        "gh api -X POST repos/o/r/pulls -f title=t",
        "bash scripts/pr-create.sh",
        "nohup ./pr-create.sh",
        "\"$ROOT/scripts/pr-create.sh\" --title t",
        "bash -c 'scripts/open-pr-create.sh'",
    ] {
        assert!(world.claude_reminds(command), "{command}");
    }
}

#[test]
fn a_mention_or_an_unreadable_command_stays_quiet() {
    let world = World::new();
    for command in [
        "gh pr list",
        "gh pr create --dry-run",
        "gh pr new --title t --dry-run",
        "echo 'gh pr create'",
        "rg \"gh pr new\" docs | head",
        "git commit -m 'gh pr create; gh api -X POST repos/o/r/pulls'",
        "cat > n.md <<'EOF'\ngh pr create\nEOF",
        "cat > n.md <<EOF\nbash scripts/pr-create.sh\nEOF",
        "echo hi # gh pr create",
        "gh issue create --body 'gh pr create'",
        "gh api repos/o/r/pulls",
        "cat scripts/pr-create.sh",
        "bash -c \"$SCRIPT\"",
        "gh pr create --title 'unbalanced",
    ] {
        assert!(!world.claude_reminds(command), "{command}");
    }
}

#[test]
fn antigravity_stops_a_call_once_in_each_conversation() {
    let world = World::new();
    let command = json!({"CommandLine": "gh pr create"});
    let allowed = json!({"decision": "allow"});
    for conversation in ["one", "../two", "\u{0}"] {
        let first = world.antigravity(conversation, "run_command", &command);
        assert_eq!(first["decision"], "deny");
        assert!(
            first["reason"]
                .as_str()
                .is_some_and(|text| text.contains("pr-erosion-check"))
        );
        // The same commit, whichever way the pull request is opened.
        let retry = world.antigravity(conversation, "pull_request_create", &json!({"title": "t"}));
        assert_eq!(retry, allowed);
    }
    assert_eq!(
        world.antigravity("new", "run_command", &json!({"CommandLine": "ls"})),
        allowed
    );
}

#[test]
fn other_events_get_no_answer() {
    let world = World::new();
    for name in ["PreInvocation", "PostToolUse"] {
        let event = json!({
            "hookEventName": name, "conversationId": "c", "toolCall": {"args": {"CommandLine": "gh pr create"}},
        });
        assert_eq!(world.run(&event), "", "{name}");
    }
}

#[test]
fn a_pull_request_with_words_before_the_command_gets_the_reminder() {
    let world = World::new();
    for command in [
        "gh --title T pr create --body b",
        "gh --title=T pr create --body b",
        "gh pr --title T create --body b",
        "gh '' pr create --title T --body b",
        "gh pr '' create --title T --body b",
        "gh $REPO_FLAG pr create --title T --body b",
        "gh -R\"$R\" o/r pr create --title T --body b",
        "gh --silent repos/{owner}/{repo}/pulls api -f title=T",
    ] {
        assert!(world.claude_reminds(command), "{command}");
    }
    for command in [
        "gh --json title pr view 1",
        "gh $REPO_FLAG pr view 1",
        "gh --help pr create --title T --body b",
        "gh '' pr list",
    ] {
        assert!(!world.claude_reminds(command), "{command}");
    }

    // Past the reading limit, remind only when a word can open a PR (`create`, `new` or `api`).
    let over_limit = (1..=6)
        .map(|i| format!("$A{i} issue $B{i} comment"))
        .collect::<Vec<_>>()
        .join(" ");
    assert!(world.claude_reminds(&format!("gh {over_limit} pr create --title T --body b")));
    assert!(!world.claude_reminds(&format!("gh {over_limit} pr list")));
}

#[test]
fn disagreeing_bases_across_readings_count_as_unknown() {
    let world = World::new();
    let repo = world.root.join("repo");
    fs::create_dir(&repo).expect("repo folder");
    let git = |args: &[&str]| {
        let status = std::process::Command::new("git")
            .args(["-C", repo.to_str().expect("utf8")])
            .args(["-c", "user.name=Test", "-c", "user.email=test@example.com"])
            .args(args)
            .status()
            .expect("git starts");
        assert!(status.success(), "git {args:?}");
    };
    git(&["init", "-q", "-b", "main"]);
    fs::write(repo.join("README.md"), "hi\n").expect("write");
    git(&["add", "."]);
    git(&["commit", "-q", "-m", "init"]);
    git(&["checkout", "-q", "-b", "topic"]);
    fs::write(repo.join("src.rs"), "fn f() {}\n").expect("write");
    git(&["add", "."]);
    git(&["commit", "-q", "-m", "code"]);
    git(&["branch", "same-code"]);
    fs::write(repo.join("notes.md"), "docs\n").expect("write");
    git(&["add", "."]);
    git(&["commit", "-q", "-m", "docs"]);
    git(&["update-ref", "refs/remotes/origin/same-code", "same-code"]);
    git(&["update-ref", "refs/remotes/origin/main", "main"]);
    git(&[
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/same-code",
    ]);

    let reminds = |command: &str| {
        let answer = world.run(&json!({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "cwd": repo,
            "tool_input": {"command": command},
        }));
        answer.contains("pr-erosion-check")
    };
    // Against `same-code`, the branch is docs-only; against `main`, it changes `src.rs`.
    assert!(!reminds("gh --base same-code --title T pr create --body b"));
    assert!(reminds("gh --base main --title T pr create --body b"));
    // Today's reading sees Default (`same-code`, docs-only), while command-first sees `main`.
    assert!(reminds("gh --base=main pr create --title T --body b"));

    // With `main` as default, today's reading sees Default (`main`), while command-first sees
    // `same-code` (docs-only). Disagreeing bases still count as unknown rather than last-one-wins.
    git(&[
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    ]);
    assert!(!reminds("gh --base same-code --title T pr create --body b"));
    assert!(reminds("gh --base=same-code pr create --title T --body b"));
}
