//! Runs the `byte-stack-hook` program as a host does.

use std::fs;
use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

/// A home folder that goes away with the value.
struct Home(PathBuf);

impl Home {
    fn new(name: &str) -> Self {
        let home =
            std::env::temp_dir().join(format!("byte-stack-hook-{name}-{}", std::process::id()));
        fs::create_dir(&home).expect("a new folder");
        Self(home.canonicalize().expect("a real path"))
    }

    fn write(&self, name: &str, value: &Value) {
        let path = self.0.join(name);
        fs::create_dir_all(path.parent().expect("a parent")).expect("folders");
        fs::write(path, value.to_string()).expect("a file");
    }

    fn command(&self, program: impl AsRef<std::ffi::OsStr>) -> Command {
        let mut command = Command::new(program);
        command
            .env_clear()
            .env("HOME", &self.0)
            .env("PATH", std::env::var_os("PATH").unwrap_or_default());
        command
    }

    fn git(&self, cwd: &Path, args: &[&str]) {
        let settings = [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
        ];
        let status = self
            .command("git")
            .args(settings)
            .args(args)
            .current_dir(cwd)
            .status();
        assert!(status.expect("git starts").success(), "git {args:?}");
    }

    fn hook(&self, root: Option<&Path>, stdin: &[u8]) -> Output {
        let mut command = self.command(env!("CARGO_BIN_EXE_byte-stack-hook"));
        if let Some(root) = root {
            command.env("CLAUDE_PLUGIN_ROOT", root);
        }
        let command = command.current_dir(&self.0).stdin(Stdio::piped());
        let mut child = command
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("the hook starts");
        // The program may close its input early.
        let _ = child.stdin.take().expect("a pipe").write_all(stdin);
        child.wait_with_output().expect("an end")
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn is_silent(output: &Output) -> bool {
    output.status.success() && output.stdout.is_empty() && output.stderr.is_empty()
}

#[test]
fn a_denial_is_json_with_exit_code_0() {
    let home = Home::new("deny");
    let command = "gh pr comment 3 --body 'Fixed in 2.1.0'";
    let event = json!({"hook_event_name": "PreToolUse", "session_id": "s", "cwd": home.0, "tool_name": "Bash",
        "tool_input": {"command": command}});
    let output = home.hook(None, event.to_string().as_bytes());
    assert!(output.status.success());
    let answer: Value = serde_json::from_slice(&output.stdout).expect("JSON");
    assert_eq!(answer["hookSpecificOutput"]["permissionDecision"], "deny");
}

#[test]
fn broken_input_is_silent() {
    let home = Home::new("broken");
    for input in [&b""[..], b"{", b"[]", b"\xff"] {
        assert!(is_silent(&home.hook(None, input)), "{input:?}");
    }
}

#[test]
fn a_stop_of_the_compaction_has_exit_code_2() {
    let home = Home::new("compact");
    home.write(
        ".claude/settings.json",
        &json!({"autoCompactWindow": 150_000}),
    );
    let entry = json!({"type": "assistant", "message": {"model": "claude-x", "usage": {"input_tokens": 118_000}}});
    home.write(
        ".claude/settings.json",
        &json!({"autoCompactWindow": 150_000}),
    );
    home.write("t.jsonl", &entry);
    let send = |event: &str, fields: Value| {
        let mut data = json!({"hook_event_name": event, "session_id": "s", "cwd": home.0,
            "transcript_path": home.0.join("t.jsonl")});
        data.as_object_mut()
            .expect("an object")
            .extend(fields.as_object().expect("an object").clone());
        home.hook(None, data.to_string().as_bytes())
    };
    assert_ne!(
        send("UserPromptSubmit", json!({"prompt": "go"})).stdout,
        b""
    );
    let output = send("PreCompact", json!({"trigger": "auto"}));
    assert_eq!(output.status.code(), Some(2), "{output:?}");
}

#[test]
fn a_due_check_for_a_release_runs_in_the_background() {
    let home = Home::new("refresh");
    let market = json!({"plugins": [{"name": "byte-stack", "source": "./plugins/byte-stack"}]});
    let manifest = "upstream/plugins/byte-stack/.claude-plugin/plugin.json";
    let upstream = home.0.join("upstream");
    home.write("upstream/.claude-plugin/marketplace.json", &market);
    home.write(manifest, &json!({"version": "1.4.0"}));
    home.git(&upstream, &["init", "-q"]);
    home.git(&upstream, &["add", "-A"]);
    home.git(&upstream, &["commit", "-qm", "one"]);
    let markets = home.0.join(".claude/plugins/marketplaces");
    fs::create_dir_all(&markets).expect("folders");
    home.git(
        &markets,
        &[
            "clone",
            "-q",
            upstream.to_str().expect("text"),
            "josh-skills",
        ],
    );
    home.write(manifest, &json!({"version": "1.9.0"}));
    home.git(&upstream, &["commit", "-qam", "two"]);

    let folder = ["plugins", "cache", "josh-skills", "byte-stack", "1.4.0"].join("/");
    home.write(
        &format!(".claude/{folder}/.claude-plugin/plugin.json"),
        &json!({"version": "1.4.0"}),
    );
    let root = home.0.join(".claude").join(folder);
    let start = |id: &str| {
        let event = json!({"hook_event_name": "SessionStart", "session_id": id, "cwd": home.0});
        let output = home.hook(Some(&root), event.to_string().as_bytes());
        String::from_utf8(output.stdout).expect("text")
    };
    assert_eq!(start("first"), "", "the answer is not there yet");
    let latest = home
        .0
        .join(".claude/plugin-drift-state/latest-josh-skills.json");
    let started = Instant::now();
    while !latest.exists() || latest.with_extension("lock").exists() {
        assert!(
            started.elapsed() < Duration::from_secs(30),
            "the check did not end"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(start("second").contains("offers 1.9.0"));
}
