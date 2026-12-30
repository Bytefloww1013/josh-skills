//! Runs a tool in a folder of its own.

use std::path::{Path, PathBuf};

use byte_stack_cli::{Context, Input, run};
use byte_stack_core::fs_safe::Fs;
use byte_stack_core::proc::{Runner, current_env};
use serde_json::Value;

/// The bmode skill of this checkout.
pub fn bmode() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../plugins/byte-stack/skills/bmode")
}

/// The surroundings of a run in a folder, without anything of the person who runs the tests.
pub fn context(cwd: &Path) -> Context {
    let mut env = current_env();
    for name in ["HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GEMINI_HOME"] {
        env.insert(name.into(), cwd.join("home").into());
    }
    env.remove(std::ffi::OsStr::new("CLAUDE_PROJECT_DIR"));
    Context {
        env,
        cwd: cwd.to_owned(),
        bmode_dir: Some(bmode()),
        runner: Runner::native(),
        fs: Fs::native(),
        input: Input::Bytes(Vec::new()),
    }
}

/// Runs a tool and checks its exit code.
pub fn tool(context: &Context, code: i32, args: &[&str]) -> Printed {
    let outcome = run(context, args.iter().map(Into::into).collect());
    let printed = Printed {
        out: String::from_utf8(outcome.out).expect("text"),
        err: String::from_utf8(outcome.err).expect("text"),
    };
    assert_eq!(outcome.code, code, "{args:?}: {printed:?}");
    printed
}

/// What a tool printed.
#[derive(Debug)]
pub struct Printed {
    pub out: String,
    pub err: String,
}

impl Printed {
    pub fn json(&self) -> Value {
        serde_json::from_str(&self.out).expect("JSON on standard output")
    }

    /// Checks that nothing of a value from outside came back.
    pub fn hides(&self, secret: &str) {
        assert!(!self.out.contains(secret), "{self:?}");
        assert!(!self.err.contains(secret), "{self:?}");
    }
}
