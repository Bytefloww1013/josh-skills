//! A throwaway home with a project in it, and calls of the hook as a host makes them.

use std::ffi::OsString;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use byte_stack_core::git::clean_git_env;
use byte_stack_core::proc::{EnvMap, Runner, current_env};
use byte_stack_hook::Hook;
use serde_json::{Value, json};

static NEXT: AtomicU32 = AtomicU32::new(0);

/// A handoff with all that the guard asks for.
pub const HANDOFF: &str = "# Handoff 2026-01-02 00:00, project @ main (abc1234)\n\n## Goal\n- the sample task\n\n## State\n\
    - Done: abc1234 adds the parser, and its tests pass.\n- Uncommitted: `src/lib.rs`: the new entry point.\n\n## Next\n\
    1. Edit `src/lib.rs` to call the parser, then run the tests.\n\n## Watch out\n- Nothing is pushed.\n";

/// A home folder outside every checkout, with a Git project in it. It goes away with the value.
#[derive(Debug)]
pub struct World {
    pub home: PathBuf,
    pub project: PathBuf,
    env: EnvMap,
}

impl World {
    pub fn new() -> Self {
        let number = NEXT.fetch_add(1, Ordering::Relaxed);
        let name = format!("byte stack hook {}-{number}", std::process::id());
        let home = std::env::temp_dir().join(name);
        fs::create_dir(&home).expect("a new folder");
        let home = home.canonicalize().expect("the folder's real path");
        let project = home.join("project");
        fs::create_dir(&project).expect("a project");
        // Only what the programs need, so that no setting of the developer's own shell decides a test.
        let mut env: EnvMap = clean_git_env(&current_env())
            .into_iter()
            .filter(|(name, _)| ["PATH", "TMPDIR", "LANG"].iter().any(|keep| name == keep))
            .collect();
        env.insert("HOME".into(), home.clone().into());
        for name in ["GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"] {
            env.insert(name.into(), "t".into());
        }
        for name in ["GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"] {
            env.insert(name.into(), "t@example.invalid".into());
        }
        let world = Self { home, project, env };
        world.git(&world.project, &["init", "-q", "-b", "main"]);
        world
    }

    pub fn set(&mut self, name: &str, value: impl Into<OsString>) {
        self.env.insert(name.into(), value.into());
    }

    pub fn unset(&mut self, name: &str) {
        self.env.remove(std::ffi::OsStr::new(name));
    }

    pub const fn env(&self) -> &EnvMap {
        &self.env
    }

    /// Writes a file below the home folder, and the folders above it.
    pub fn write(&self, name: &str, content: impl AsRef<[u8]>) -> PathBuf {
        let path = self.home.join(name);
        fs::create_dir_all(path.parent().expect("a parent")).expect("folders");
        fs::write(&path, content).expect("a written file");
        path
    }

    pub fn write_json(&self, name: &str, value: &Value) -> PathBuf {
        self.write(name, value.to_string())
    }

    /// Runs a Git command that has to work, and returns what it printed.
    pub fn git(&self, cwd: &Path, args: &[&str]) -> String {
        let output = Command::new("git")
            .args(["-c", "commit.gpgsign=false"])
            .args(args)
            .current_dir(cwd)
            .env_clear()
            .envs(&self.env)
            .output()
            .expect("git starts");
        assert!(
            output.status.success(),
            "git {args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout).expect("text")
    }

    /// Sends one event of a session that works on `root`.
    pub fn send_in(&self, root: &Path, event: &str, session: &str, fields: Value) -> Answer {
        let mut env = self.env.clone();
        env.entry("CLAUDE_PROJECT_DIR".into())
            .or_insert_with(|| root.into());
        let mut data = json!({"hook_event_name": event, "session_id": session, "cwd": root});
        let Value::Object(fields) = fields else {
            panic!("the fields are an object");
        };
        data.as_object_mut().expect("an object").extend(fields);
        run_hook(env, data.to_string().as_bytes())
    }

    /// Sends one event of a session that works on the project.
    pub fn send(&self, event: &str, session: &str, fields: Value) -> Answer {
        self.send_in(&self.project, event, session, fields)
    }

    /// Sends a `PreToolUse`.
    pub fn before(&self, session: &str, tool: &str, input: &Value) -> Answer {
        self.send(
            "PreToolUse",
            session,
            json!({"tool_name": tool, "tool_input": input}),
        )
    }

    /// Asks whether a shell command may run.
    pub fn bash(&self, command: &str) -> Answer {
        self.before("shell", "Bash", &json!({"command": command}))
    }

    pub fn state_file(&self, session: &str) -> PathBuf {
        self.home
            .join(".claude/handoff-state")
            .join(format!("{session}.json"))
    }

    pub fn state(&self, session: &str) -> Value {
        fs::read(self.state_file(session)).map_or(Value::Null, |bytes| {
            serde_json::from_slice(&bytes).expect("a JSON state")
        })
    }
}

impl Drop for World {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.home);
    }
}

/// Runs the hook in this process with exactly these bytes and variables.
pub fn run_hook(env: EnvMap, stdin: &[u8]) -> Answer {
    let reply = Hook::new(Runner::native(), env).run(stdin);
    Answer {
        stdout: reply.stdout,
        stderr: reply.stderr,
        code: reply.code,
    }
}

/// What the hook answered.
#[derive(Debug, PartialEq, Eq)]
pub struct Answer {
    pub stdout: String,
    pub stderr: String,
    pub code: i32,
}

impl Answer {
    pub fn is_silent(&self) -> bool {
        self.stdout.is_empty() && self.stderr.is_empty() && self.code == 0
    }

    /// The JSON answer, or null.
    pub fn json(&self) -> Value {
        serde_json::from_str(&self.stdout).unwrap_or(Value::Null)
    }

    pub fn field(&self, name: &str) -> Value {
        self.json()["hookSpecificOutput"][name].clone()
    }

    fn text(&self, name: &str) -> String {
        self.field(name).as_str().unwrap_or_default().to_owned()
    }

    /// The text that the model gets.
    pub fn context(&self) -> String {
        self.text("additionalContext")
    }

    /// Why the tool must not run, or an empty text.
    pub fn denial(&self) -> String {
        if self.field("permissionDecision") == "deny" {
            self.text("permissionDecisionReason")
        } else {
            String::new()
        }
    }
}

/// Seconds since 1970.
pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("a clock")
        .as_secs()
}

/// Makes a file look as if it last changed some seconds ago.
pub fn age(path: &Path, seconds: u64) {
    let file = fs::File::options().write(true).open(path).expect("a file");
    file.set_modified(SystemTime::now() - Duration::from_secs(seconds))
        .expect("a new time");
}
