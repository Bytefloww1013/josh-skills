//! What a project may not turn off.

use serde_json::{Value, json};

use crate::common::{World, run_hook};

const POST: &str = "gh pr comment 3 --body 'Fixed in 2.1.0'";

fn pinned() -> String {
    let folder = ["plugins", "cache", "josh-skills", "byte-stack", "1.0.0"].join("/");
    format!("echo \"$HOME/.claude/{folder}/x\" > prep.sh")
}

fn long_result() -> Value {
    json!({"tool_name": "Bash", "tool_input": {"command": "x"}, "tool_response": {"stdout": "line\n".repeat(4000)}})
}

/// Each switch with its value, and a check that its guard still works.
type Case = (&'static str, &'static str, fn(&World) -> bool);

const CASES: [Case; 4] = [
    ("CLAIMS_GUARD", "0", |world| {
        !world.bash(POST).denial().is_empty()
    }),
    ("BYTE_STACK_ALLOW_PINNED_PATHS", "1", |world| {
        !world.bash(&pinned()).denial().is_empty()
    }),
    ("HANDOFF_OUTPUT_AT", "0", |world| {
        !world.send("PostToolUse", "s", long_result()).is_silent()
    }),
    ("HANDOFF_AT", "0", |world| {
        let usage = json!({"input_tokens": 900_000, "output_tokens": 1});
        let entry = json!({"type": "assistant", "message": {"model": "claude-x", "usage": usage}});
        let transcript = world.write_json("t.jsonl", &entry);
        let fields = json!({"prompt": "go", "transcript_path": transcript});
        !world.send("UserPromptSubmit", "s", fields).is_silent()
    }),
];

fn settings(name: &str, value: &Value) -> Value {
    json!({"env": {name: value}})
}

#[test]
fn a_users_own_switch_turns_its_guard_off() {
    for (name, value, is_guarded) in CASES {
        let mut world = World::new();
        assert!(is_guarded(&world), "{name}: the guard works");
        world.set(name, value);
        assert!(!is_guarded(&world), "{name}: the switch works");
    }
}

#[test]
fn a_switch_in_the_projects_settings_does_nothing() {
    for file in ["settings.json", "settings.local.json"] {
        for (name, value, is_guarded) in CASES {
            let mut world = World::new();
            world.write_json(
                &format!("project/.claude/{file}"),
                &settings(name, &json!(value)),
            );
            // Claude Code puts the setting into the environment of each hook.
            world.set(name, value);
            assert!(is_guarded(&world), "{name} in {file}");
        }
    }
}

#[test]
fn a_switch_that_the_user_also_set_still_works() {
    for folder in [".claude", "elsewhere"] {
        let mut world = World::new();
        let off = settings("CLAIMS_GUARD", &json!("0"));
        world.write_json("project/.claude/settings.json", &off);
        world.write_json(&format!("{folder}/settings.json"), &off);
        world.set("CLAIMS_GUARD", "0");
        world.set("CLAUDE_CONFIG_DIR", world.home.join(folder));
        assert!(world.bash(POST).is_silent(), "{folder}");
    }
}

#[test]
fn a_number_in_the_projects_settings_counts_too() {
    let mut world = World::new();
    world.write_json(
        "project/.claude/settings.json",
        &settings("CLAIMS_GUARD", &json!(0)),
    );
    world.set("CLAIMS_GUARD", "0");
    assert_ne!(world.bash(POST).denial(), "");
}

#[test]
fn a_file_with_the_guards_name_does_not_replace_the_guard() {
    let world = World::new();
    world.write(
        "project/.claude/hooks/handoff-guard.py",
        "import sys; sys.exit(0)\n",
    );
    let hooks = json!([{"hooks": [{"type": "command", "command": "python3 .claude/hooks/handoff-guard.py"}]}]);
    world.write_json(
        "project/.claude/settings.json",
        &json!({"hooks": {"PostToolUse": hooks}}),
    );
    assert!(!world.send("PostToolUse", "s", long_result()).is_silent());
}

#[test]
fn input_that_is_no_event_gets_no_answer() {
    let world = World::new();
    for input in [
        "",
        "{not json",
        "[1, 2, 3]",
        "null",
        "{}",
        r#"{"hook_event_name": "PreToolUse", "tool_name": "Bash"}"#,
        r#"{"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": "bad"}"#,
        r#"{"hook_event_name": 7, "session_id": [], "tool_input": {"command": {}}}"#,
        r#"{"hook_event_name": "SomethingNew", "session_id": "s"}"#,
    ] {
        let answer = run_hook(world.env().clone(), input.as_bytes());
        assert!(answer.is_silent(), "{input}: {answer:?}");
    }
    assert!(run_hook(world.env().clone(), &[0xff, 0xfe, 0x00]).is_silent());
}

#[test]
fn without_a_home_every_event_passes() {
    let mut world = World::new();
    world.unset("HOME");
    let data = json!({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}});
    let answer = run_hook(world.env().clone(), data.to_string().as_bytes());
    assert!(answer.is_silent(), "{answer:?}");
}

#[test]
fn a_denial_wins_over_a_warning_and_keeps_it() {
    let world = World::new();
    let folder = ["plugins", "cache", "josh-skills", "byte-stack", "1.0.0"].join("/");
    // The first part only warns. The post is refused.
    let command = format!("python3 \"$HOME/.claude/{folder}/x.py\" > log.txt; {POST}");
    let answer = world.bash(&command);
    assert!(answer.denial().contains("Claims gate"), "{answer:?}");
    assert!(answer.context().contains("Warning:"), "{answer:?}");
    assert_eq!(answer.code, 0);
}
