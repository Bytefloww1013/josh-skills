//! What a host sends to a hook, and what it gets back.

use std::io::{Error, ErrorKind, Result, Write};
use std::path::{Path, PathBuf};

use byte_stack_core::hook::{Event, HookInput, HookOutput, Host, McpArgs, render};
use byte_stack_core::proc::{EnvMap, finish};
use serde_json::{Value, json};

fn read(value: &Value) -> HookInput {
    HookInput::parse(value.to_string().as_bytes(), &EnvMap::new()).expect("an object")
}

fn answer(host: Host, event: &Event, output: &HookOutput) -> Value {
    serde_json::from_str(&render(host, event, output)).expect("JSON")
}

#[test]
fn input_that_is_no_object_is_ignored() {
    for bytes in [
        &b""[..],
        b"  ",
        b"{",
        b"[]",
        b"null",
        b"\"x\"",
        b"\xff",
        b"{}{}",
    ] {
        assert_eq!(HookInput::parse(bytes, &EnvMap::new()), None);
    }
    let deep = "[".repeat(200_000);
    assert_eq!(HookInput::parse(deep.as_bytes(), &EnvMap::new()), None);
}

#[test]
fn claude_code_input_is_read() {
    let env = EnvMap::from([("CLAUDE_PLUGIN_ROOT".into(), "/plugins/x".into())]);
    let bytes = json!({
        "hook_event_name": "PostToolUse", "session_id": "s", "cwd": "/work", "transcript_path": "/t.jsonl",
        "tool_name": "Edit", "tool_input": {"file_path": "a.md"}, "agent_id": "a1",
        "tool_response": {"stdout": "x", "newKey": [1]},
    });
    let input = HookInput::parse(bytes.to_string().as_bytes(), &env).expect("an object");
    assert_eq!(
        (input.host, &input.event),
        (Host::ClaudeCode, &Event::PostToolUse)
    );
    assert_eq!(input.tool_file_path(), Some(Path::new("a.md")));
    assert_eq!(input.tool_cwd(), Some(PathBuf::from("/work")));
    assert_eq!(input.plugin_root, Some(PathBuf::from("/plugins/x")));
    assert!(input.is_subagent());
    // A key that this crate doesn't know stays.
    assert_eq!(
        input.tool_response.map(Value::from),
        Some(json!({"stdout": "x", "newKey": [1]}))
    );
}

#[test]
fn antigravity_input_is_read() {
    let input = read(&json!({
        "hookEventName": "PreToolUse", "conversationId": "c", "workspacePaths": ["/one", "/two"],
        "toolCall": {"id": "1", "name": "run_command", "args": {"CommandLine": "ls", "Cwd": "/sub"}},
    }));
    assert_eq!(
        (input.host, &input.event),
        (Host::Antigravity, &Event::PreToolUse)
    );
    assert_eq!(input.tool_name.as_deref(), Some("run_command"));
    assert_eq!(input.tool_command(), Some("ls"));
    assert_eq!(input.tool_cwd(), Some(PathBuf::from("/sub")));
    assert_eq!(input.cwd, Some(PathBuf::from("/one")));
    assert_eq!(input.session_id.as_deref(), Some("c"));
    let nul = read(&json!({"cwd": "/work", "toolCall": {"args": {"Cwd": "\u{0}"}}}));
    assert_eq!(nul.tool_cwd(), Some(PathBuf::from("/work")));
}

#[test]
fn wrong_types_count_as_missing() {
    let input = read(&json!({
        "hook_event_name": 7, "session_id": [], "cwd": {}, "tool_name": null, "tool_input": "x",
        "tool_response": "text", "agent_id": "",
    }));
    assert_eq!(input.event, Event::Unknown(String::new()));
    assert_eq!(
        (
            input.session_id.as_ref(),
            input.cwd.as_ref(),
            input.tool_command()
        ),
        (None, None, None)
    );
    assert!(input.tool_response.is_none() && !input.is_subagent());
    let compact = read(&json!({"hook_event_name": "PreCompact", "trigger": "auto"}));
    assert_eq!(
        compact.event,
        Event::PreCompact {
            trigger: "auto".to_owned(),
            custom_instructions: String::new(),
        }
    );
}

#[test]
fn a_denial_wins_over_the_other_guards() {
    let changed = HookOutput {
        updated_input: json!({"command": "ls"}).as_object().cloned(),
        ..HookOutput::context("one")
    };
    let all = HookOutput::merge([
        changed.clone(),
        HookOutput::denial("a"),
        HookOutput::denial("b"),
    ]);
    let expected = json!({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "a\n\nb",
        "additionalContext": "one",
    }});
    assert_eq!(answer(Host::ClaudeCode, &Event::PreToolUse, &all), expected);
    assert_eq!(
        answer(Host::Antigravity, &Event::PreToolUse, &all),
        json!({"decision": "deny", "reason": "a\n\nb"})
    );
    let alone = answer(Host::ClaudeCode, &Event::PreToolUse, &changed);
    assert_eq!(
        alone["hookSpecificOutput"]["updatedInput"],
        json!({"command": "ls"})
    );
}

#[test]
fn exit_code_2_wins() {
    let code = |codes: &[i32]| {
        HookOutput::merge(codes.iter().map(|&exit_code| HookOutput {
            exit_code,
            ..HookOutput::default()
        }))
        .exit_code
    };
    assert_eq!(
        [code(&[]), code(&[0, 1]), code(&[2, 1]), code(&[1, 2, 0])],
        [0, 1, 2, 2]
    );
}

#[test]
fn an_empty_answer_is_what_each_host_expects() {
    let nothing = HookOutput::default();
    assert_eq!(render(Host::ClaudeCode, &Event::PreToolUse, &nothing), "");
    assert_eq!(
        answer(Host::Antigravity, &Event::PreToolUse, &nothing),
        json!({"decision": "allow"})
    );
    assert_eq!(
        answer(Host::Antigravity, &Event::PreInvocation, &nothing),
        json!({})
    );
}

#[test]
fn plain_text_and_context_share_one_answer() {
    let start = Event::SessionStart {
        source: "startup".to_owned(),
    };
    let plain = HookOutput {
        plain_stdout: vec!["old plugin".to_owned()],
        ..HookOutput::default()
    };
    assert_eq!(render(Host::ClaudeCode, &start, &plain), "old plugin\n");
    let both = HookOutput::merge([plain.clone(), HookOutput::context("resume")]);
    assert_eq!(
        answer(Host::ClaudeCode, &start, &both)["hookSpecificOutput"]["additionalContext"],
        "resume\n\nold plugin"
    );
    assert_eq!(
        answer(Host::Antigravity, &Event::PreInvocation, &plain),
        json!({"injectSteps": [{"systemMessage": {"systemMessage": "old plugin"}}]})
    );
}

struct Broken;

impl Write for Broken {
    fn write(&mut self, _: &[u8]) -> Result<usize> {
        Err(Error::from(ErrorKind::BrokenPipe))
    }

    fn flush(&mut self) -> Result<()> {
        Ok(())
    }
}

#[test]
fn a_failed_write_changes_the_exit_code() {
    let mut err = Vec::new();
    assert_eq!(finish(&mut Broken, &mut err, b"PASS", 0), 2);
    assert_eq!(err, b"can't write the output\n");
    assert_eq!(finish(&mut Broken, &mut Broken, b"PASS", 0), 2);
}

#[test]
fn the_plugin_folder_comes_from_the_host_or_the_launcher() {
    let antigravity =
        br#"{"hookEventName":"PreToolUse","toolCall":{"name":"run_command","args":{}}}"#;
    let claude = br#"{"hook_event_name":"PreToolUse","tool_name":"Bash"}"#;
    let host = "CLAUDE_PLUGIN_ROOT";
    let launcher = "BYTE_STACK_PLUGIN_ROOT";
    for (vars, expected) in [
        (&[][..], None),
        (&[(launcher, "/b")][..], Some("/b")),
        (&[(host, "/a"), (launcher, "/b")], Some("/a")),
        (&[(host, ""), (launcher, "/b")], Some("/b")),
        (&[(host, "/a\0"), (launcher, "/b")], Some("/b")),
        (&[(launcher, "")], None),
        (&[(launcher, "/b\0")], None),
    ] {
        let env = vars
            .iter()
            .map(|&(name, value)| (name.into(), value.into()))
            .collect();
        for input in [&antigravity[..], &claude[..]] {
            let input = HookInput::parse(input, &env).expect("an object");
            assert_eq!(input.plugin_root, expected.map(Into::into), "{vars:?}");
        }
    }
}

#[test]
fn an_mcp_tool_is_found_behind_the_tools_that_call_it() {
    let base = |name: &str, args: Value| {
        let event = json!({"toolCall": {"name": name, "args": args}});
        let McpArgs::Known(args) = read(&event).mcp_tool_args("pull_request_create")? else {
            return Some("unreadable".to_owned());
        };
        Some(
            args.get("base")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned(),
        )
    };
    let args = json!({"base": "dev"});
    let inner = json!({"name": "pull_request_create", "arguments": args});
    for (name, args) in [
        ("pull_request_create", args.clone()),
        ("mcp__t3-code__pull_request_create", args.clone()),
        ("tool_call", inner.clone()),
        (
            "mcp__t3-code__tool_call",
            json!({"toolName": "pull_request_create", "args": args.to_string()}),
        ),
        (
            "call_mcp_tool",
            json!({"ServerName": "t3-code", "ToolName": "tool_call", "Arguments": inner}),
        ),
    ] {
        assert_eq!(
            base(name, args.clone()).as_deref(),
            Some("dev"),
            "{name} {args}"
        );
    }
    for (args, expected) in [
        (json!({}), ""),
        (json!({"arguments": null}), ""),
        (json!({"arguments": null, "args": args}), "dev"),
        (json!({"arguments": "not-json"}), "unreadable"),
        (json!({"arguments": "[]"}), "unreadable"),
        (json!({"arguments": ["base"]}), "unreadable"),
        (json!({"arguments": "not-json", "args": args}), "unreadable"),
    ] {
        let mut call = args;
        call["name"] = "pull_request_create".into();
        assert_eq!(
            base("tool_call", call.clone()).as_deref(),
            Some(expected),
            "{call}"
        );
    }
    let mut endless = json!({});
    for _ in 0..50 {
        endless = json!({"name": "tool_call", "arguments": endless});
    }
    for (name, args) in [
        ("pull_request_read", json!({"name": "pull_request_create"})),
        ("mypull_request_create", json!({})),
        (
            "tool_call",
            json!({"name": "comment", "arguments": {"body": "pull_request_create"}}),
        ),
        (
            "tool_call",
            json!({"arguments": {"name": "pull_request_create"}}),
        ),
        ("tool_call", endless),
    ] {
        assert_eq!(base(name, args), None, "{name}");
    }
}
