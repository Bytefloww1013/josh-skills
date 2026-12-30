//! The handoff guard: when it asks for a handoff, what it lets through until then, and what comes back after a compaction.

use std::fs;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};

use crate::common::{Answer, HANDOFF, World, age};

/// Claude Code compacts this far below the window.
const RESERVE: i64 = 33_000;

const PRIMARY: &str = "claude-opus-5-5";
const SECONDARY: &str = "claude-fable-5-2";
const COMPACT: &str = "claude-sonnet-5-5";
const DEFAULT_1M: &str = "claude-haiku-5-5";
const LEGACY_200K: &str = "claude-haiku-4-5-20251001";
const UNKNOWN: &str = "claude-model-1";

const PRIMARY_COMPACTS: i64 = 302_000;
const PRIMARY_HANDOFF: i64 = 267_000;

/// A home whose settings name a window for three models, and a project that ignores `handoff/`.
fn world() -> World {
    let world = World::new();
    world.write("project/.gitignore", "handoff/\n");
    world.write_json(
        ".claude/settings.json",
        &json!({"modelSettings": {
            PRIMARY: {"autoCompactWindow": 335_000},
            SECONDARY: {"autoCompactWindow": 335_000},
            COMPACT: {"autoCompactWindow": 150_000},
        }}),
    );
    world
}

const fn points(window: i64) -> (i64, i64) {
    (window - RESERVE, window - RESERVE - 35_000)
}

fn usage(tokens: i64) -> Value {
    json!({
        "input_tokens": 3,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": tokens - 1053,
        "output_tokens": 50,
    })
}

fn reply(model: &str, tokens: i64) -> Value {
    json!({"type": "assistant", "isSidechain": false, "message": {"model": model, "usage": usage(tokens)}})
}

/// A compaction that ran a little after now, so that it is newer than each state in the test.
fn boundary(pre: i64) -> Value {
    json!({
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": "2099-01-01T00:00:00.000Z",
        "compactMetadata": {"trigger": "auto", "preTokens": pre},
    })
}

fn lines(entries: &[Value]) -> String {
    let user = json!({"type": "user", "message": {"role": "user", "content": "go on"}});
    let lines: Vec<String> = std::iter::once(&user)
        .chain(entries)
        .map(Value::to_string)
        .collect();
    lines.join("\n") + "\n"
}

/// Sends events with a transcript that holds `entries`.
trait Talk {
    fn talk(&self, event: &str, session: &str, entries: &[Value], fields: Value) -> Answer;
    fn prompt(&self, session: &str, model: &str, tokens: i64) -> Answer;
    fn compact(&self, session: &str, tokens: i64, fields: Value) -> Answer;
    fn save(&self, session: &str) -> PathBuf;
}

impl Talk for World {
    fn talk(&self, event: &str, session: &str, entries: &[Value], mut fields: Value) -> Answer {
        let path = self.write(&format!("{session}.jsonl"), lines(entries));
        fields["transcript_path"] = path.to_str().into();
        self.send(event, session, fields)
    }

    fn prompt(&self, session: &str, model: &str, tokens: i64) -> Answer {
        self.talk(
            "UserPromptSubmit",
            session,
            &[reply(model, tokens)],
            json!({}),
        )
    }

    /// An automatic `PreCompact`, unless the fields say otherwise.
    fn compact(&self, session: &str, tokens: i64, mut fields: Value) -> Answer {
        if fields.get("trigger").is_none() {
            fields["trigger"] = "auto".into();
        }
        self.talk("PreCompact", session, &[reply(PRIMARY, tokens)], fields)
    }

    /// Writes a complete handoff where the guard named it.
    fn save(&self, session: &str) -> PathBuf {
        let path = PathBuf::from(self.state(session)["path"].as_str().expect("a named path"));
        fs::create_dir_all(path.parent().expect("a folder")).expect("handoff/");
        fs::write(&path, HANDOFF).expect("a handoff");
        let answer = self.send(
            "PostToolUse",
            session,
            json!({"tool_name": "Write", "tool_input": {"file_path": path}}),
        );
        assert!(answer.context().starts_with("Handoff saved"), "{answer:?}");
        path
    }
}

#[track_caller]
fn assert_required(answer: &Answer, tokens: i64, autocompact: i64) {
    let text = answer.context();
    assert!(
        text.starts_with("HANDOFF REQUIRED")
            && text.contains(&format!("context is {tokens} tokens"))
            && text.contains(&format!("autocompact runs at {autocompact}."))
            && text.contains("byte-handoff skill")
            && answer.stderr.is_empty(),
        "at {tokens} of {autocompact}: {answer:?}"
    );
}

#[track_caller]
fn assert_armed(world: &World, session: &str) {
    let state = world.state(session);
    assert!(state.is_null() || state["status"] == "off", "{state}");
}

fn is_blocked(world: &World, session: &str) -> bool {
    let input = json!({"file_path": world.project.join("app.py")});
    world
        .before(session, "Edit", &input)
        .denial()
        .contains("only handoff work")
}

#[test]
fn each_model_gets_the_notice_at_its_own_point() {
    let world = world();
    for (model, window) in [
        (PRIMARY, 335_000),
        (SECONDARY, 335_000),
        (COMPACT, 150_000),
        (DEFAULT_1M, 1_000_000),
        (LEGACY_200K, 200_000),
        (UNKNOWN, 200_000),
        ("claude-sonnet-4-5-20250929", 200_000),
        ("claude-sonnet-4-5-20250929[1m]", 1_000_000),
        ("claude-opus-4-6", 200_000),
        ("claude-opus-4-7", 1_000_000),
        ("claude-opus-4-20250514", 200_000),
        ("claude-3-5-sonnet-20241022", 200_000),
    ] {
        let (autocompact, handoff) = points(window);
        assert!(
            world.prompt(model, model, handoff - 1).is_silent(),
            "{model}"
        );
        assert_armed(&world, model);
        let answer = world.talk(
            "PostToolUse",
            model,
            &[reply(model, handoff)],
            json!({"tool_name": "Read"}),
        );
        assert_required(&answer, handoff, autocompact);
        let file = fs::read_dir(world.home.join(".claude/handoff-state"))
            .expect("states")
            .filter_map(|entry| Some(entry.ok()?.path()))
            .find(|path| {
                path.file_stem()
                    .is_some_and(|stem| *stem == *model.replace(['[', ']'], "_"))
            })
            .expect("a state");
        let text = fs::read_to_string(file.with_extension("json")).expect("a state");
        let state: Value = serde_json::from_str(&text).expect("JSON");
        assert_eq!(
            (&state["status"], &state["at"]),
            (&json!("pending"), &json!(handoff))
        );
    }
}

#[test]
fn a_subagent_is_neither_measured_nor_blocked() {
    let world = world();
    let fields = json!({"agent_id": "a1", "tool_name": "Read"});
    let answer = world.talk("PostToolUse", "sub", &[reply(SECONDARY, 900_000)], fields);
    assert!(answer.is_silent(), "{answer:?}");
    assert_eq!(world.state("sub"), Value::Null);

    world.prompt("main", PRIMARY, PRIMARY_HANDOFF);
    assert!(is_blocked(&world, "main"));
    let input = json!({"file_path": world.project.join("app.py")});
    let fields = json!({"agent_id": "a1", "tool_name": "Edit", "tool_input": input});
    assert!(world.send("PreToolUse", "main", fields).is_silent());
}

#[test]
fn variables_move_the_points() {
    let cases = [
        ("HANDOFF_AT", "100000", COMPACT, 100_000, 117_000),
        ("HANDOFF_WINDOW", "400000", UNKNOWN, 332_000, 367_000),
        (
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
            "400000",
            UNKNOWN,
            332_000,
            367_000,
        ),
        (
            "CLAUDE_CODE_DISABLE_1M_CONTEXT",
            "1",
            DEFAULT_1M,
            132_000,
            167_000,
        ),
        (
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            "200k",
            PRIMARY,
            132_000,
            167_000,
        ),
        (
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            "60000",
            PRIMARY,
            32_000,
            67_000,
        ),
        (
            "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
            "0.2M",
            PRIMARY,
            132_000,
            167_000,
        ),
        (
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
            "8000",
            LEGACY_200K,
            144_000,
            179_000,
        ),
        (
            "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
            "50",
            COMPACT,
            30_000,
            65_000,
        ),
    ];
    for (name, value, model, handoff, autocompact) in cases {
        let mut world = world();
        world.set(name, value);
        assert!(
            world.prompt("s", model, handoff - 1).is_silent(),
            "{name}={value}"
        );
        assert_required(&world.prompt("s", model, handoff), handoff, autocompact);
    }
}

#[test]
fn a_users_handoff_at_0_turns_everything_off() {
    let mut world = world();
    world.set("HANDOFF_AT", "0");
    assert!(world.prompt("s", PRIMARY, 900_000).is_silent());
    assert_eq!(world.state("s"), Value::Null);
    let long = json!({"tool_name": "Bash", "tool_response": {"stdout": "x".repeat(20_000)}});
    assert!(world.send("PostToolUse", "s", long).is_silent());
    let file = world.write("project/runs/report.md", report());
    assert!(
        world
            .before("s", "Read", &json!({"file_path": file}))
            .is_silent()
    );
}

#[test]
fn settings_rank_as_in_claude_code() {
    let world = world();
    world.write_json(
        "project/.claude/settings.json",
        &json!({"autoCompactWindow": 300_000, "modelSettings": {COMPACT: {"autoCompactWindow": 180_000}}}),
    );
    // The project's model entry, its general entry, and the model's own window as the limit.
    for (model, window) in [
        (COMPACT, 180_000),
        (SECONDARY, 300_000),
        (LEGACY_200K, 200_000),
    ] {
        let (autocompact, handoff) = points(window);
        assert_required(&world.prompt(model, model, handoff), handoff, autocompact);
    }
    world.write_json(
        "project/.claude/settings.local.json",
        &json!({"autoCompactWindow": 250_000}),
    );
    assert_required(&world.prompt("local", COMPACT, 182_000), 182_000, 217_000);
}

#[test]
fn auto_means_the_models_own_window_and_keys_match_exactly() {
    let world = world();
    let settings = "project/.claude/settings.json";
    world.write_json(settings, &json!({"autoCompactWindow": "auto"}));
    assert_required(&world.prompt("auto", PRIMARY, 932_000), 932_000, 967_000);

    // `claude-opus-5` is another model than `claude-opus-5-5`.
    world.write_json(
        settings,
        &json!({"modelSettings": {"claude-opus-5": {"autoCompactWindow": 150_000}}}),
    );
    assert!(world.prompt("key", PRIMARY, 82_000).is_silent());
    assert_required(
        &world.prompt("key", PRIMARY, PRIMARY_HANDOFF),
        PRIMARY_HANDOFF,
        PRIMARY_COMPACTS,
    );

    // A date and `[1m]` don't make another model.
    world.write_json(
        settings,
        &json!({"modelSettings": {"claude-haiku-4-5": {"autoCompactWindow": 150_000}}}),
    );
    assert_required(&world.prompt("dated", LEGACY_200K, 82_000), 82_000, 117_000);
}

#[test]
fn output_tokens_count_and_only_the_last_iteration_does() {
    let world = world();
    let usage_of = |read: i64| {
        json!({
            "input_tokens": 3,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": read,
            "output_tokens": 1000,
        })
    };
    let entry =
        json!({"type": "assistant", "message": {"model": PRIMARY, "usage": usage_of(264_997)}});
    let answer = world.talk("UserPromptSubmit", "output", &[entry], json!({}));
    assert_required(&answer, PRIMARY_HANDOFF, PRIMARY_COMPACTS);

    // The top-level numbers of a reply that called the advisor add up both of its message iterations.
    let advisor = |before: i64, after: i64| {
        let iteration = |tokens: i64| {
            let mut one = usage(tokens);
            one["type"] = "message".into();
            one
        };
        let mut total = usage(before + after);
        total["iterations"] = json!([
            iteration(before),
            {"type": "advisor_message", "model": SECONDARY, "input_tokens": 177_000, "output_tokens": 9000},
            iteration(after),
        ]);
        json!({"type": "assistant", "message": {"model": PRIMARY, "usage": total}})
    };
    let entries = [reply(PRIMARY, 1000), advisor(172_000, 175_000)];
    assert!(
        world
            .talk("UserPromptSubmit", "advisor", &entries, json!({}))
            .is_silent()
    );
    let entries = [reply(PRIMARY, 1000), advisor(263_000, PRIMARY_HANDOFF)];
    let answer = world.talk("UserPromptSubmit", "advisor", &entries, json!({}));
    assert_required(&answer, PRIMARY_HANDOFF, PRIMARY_COMPACTS);
}

#[test]
fn an_earlier_compaction_lowers_the_point_of_the_same_model() {
    let world = world();
    let entries = [
        reply(PRIMARY, 140_000),
        boundary(150_000),
        reply(PRIMARY, 115_000),
    ];
    let answer = world.talk("UserPromptSubmit", "same", &entries, json!({}));
    assert_required(&answer, 115_000, 150_000);

    let entries = [
        reply(SECONDARY, 140_000),
        boundary(150_000),
        reply(PRIMARY, 115_000),
    ];
    assert!(
        world
            .talk("UserPromptSubmit", "other", &entries, json!({}))
            .is_silent()
    );

    let mut manual = boundary(150_000);
    manual["compactMetadata"]["trigger"] = "manual".into();
    let entries = [reply(PRIMARY, 140_000), manual, reply(PRIMARY, 115_000)];
    assert!(
        world
            .talk("UserPromptSubmit", "manual", &entries, json!({}))
            .is_silent()
    );
}

#[test]
fn the_named_path_is_in_the_project_and_not_in_the_shells_repository() {
    let mut world = world();
    let nested = world.project.join("nested");
    fs::create_dir(&nested).expect("a folder");
    world.git(&nested, &["init", "-q"]);
    world.set("CLAUDE_PROJECT_DIR", world.project.clone());
    let transcript = world.write("nested.jsonl", lines(&[reply(PRIMARY, PRIMARY_HANDOFF)]));
    let session = "check-nested";
    let answer = world.send_in(
        &nested,
        "UserPromptSubmit",
        session,
        json!({"transcript_path": transcript}),
    );
    let state = world.state(session);
    let path = state["path"].as_str().expect("a path");
    let name = path
        .strip_prefix(world.project.join("handoff").to_str().expect("text"))
        .expect("in the project's handoff/");
    // handoff-<date>-<time>-<the session's first 8 letters and digits>.md
    let shape: String = name
        .chars()
        .map(|c| if c.is_ascii_digit() { '0' } else { c })
        .collect();
    assert_eq!(shape, "/handoff-00000000-000000-checknes.md");
    assert!(answer.context().contains(path));

    let edit =
        json!({"tool_name": "Edit", "tool_input": {"file_path": world.project.join("app.py")}});
    let answer = world.send_in(&nested, "PreToolUse", session, edit);
    assert!(answer.denial().contains(path), "{answer:?}");
    let write = json!({"tool_name": "Write", "tool_input": {"file_path": path}});
    assert!(
        world
            .send_in(&nested, "PreToolUse", session, write)
            .is_silent()
    );
}

#[test]
fn while_pending_only_handoff_work_runs() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    assert!(is_blocked(&world, "s"));
    for tool in [
        "mcp__host__delegate_task",
        "Agent",
        "Task",
        "MultiEdit",
        "WebFetch",
    ] {
        let answer = world.before("s", tool, &json!({}));
        assert!(
            answer.denial().contains("only handoff work"),
            "{tool}: {answer:?}"
        );
    }
    for tool in [
        "Grep",
        "Glob",
        "Skill",
        "ToolSearch",
        "mcp__codegraph__codegraph_explore",
        "mcp__ccd_x",
    ] {
        assert!(world.before("s", tool, &json!({})).is_silent(), "{tool}");
    }
    // A name that only starts like the folder, and a path that leaves it again.
    for path in ["handoff2/a.md", "handoff/../app.py", "handoff"] {
        let input = json!({"file_path": world.project.join(path)});
        assert!(
            !world.before("s", "Write", &input).denial().is_empty(),
            "{path}"
        );
    }
    let answer = world.talk(
        "UserPromptSubmit",
        "s",
        &[reply(PRIMARY, 268_000)],
        json!({}),
    );
    assert!(
        answer
            .context()
            .starts_with("Reminder: the handoff is still required")
    );
}

#[test]
fn while_pending_the_shell_only_reads_and_commits() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    let refusal = |command: &str| {
        world
            .before("s", "Bash", &json!({"command": command}))
            .denial()
    };
    for allowed in [
        "git status && mkdir -p handoff",
        "git -C /repo log -1 --stat",
        "rtk git diff",
        "git --no-pager show HEAD",
        "git add -- handoff/a.md && git commit -m 'docs: a > b & c' -m \"see $x; done\" -- handoff/a.md",
        "for p in a b; do test -e $p; done",
        "for p in a b; do\n  test -e \"$p\" || echo \"missing $p\"\ndone",
        "(git status; ls -la) | head -5",
        "wc -lc handoff/a.md",
        "date +%Y%m%d-%H%M%S",
        "git check-ignore -q handoff/",
    ] {
        assert_eq!(refusal(allowed), "", "{allowed}");
    }
    for refused in [
        "echo x > src/lib.rs",
        "echo x >> src/lib.rs",
        "echo x >| src/lib.rs",
        "git diff &> out.txt",
        "cat < /etc/passwd",
        "cat <<'EOF'\nx\nEOF",
        "git status &",
        "git status & cargo build",
        "echo $(cargo build)",
        "echo \"$(cargo build)\"",
        "echo `cargo build`",
        "echo \"`cargo build`\"",
        "cat <(cargo build)",
        "echo ${x:-$(cargo build)}",
        "cargo test",
        "git status; cargo test",
        "git status\ncargo test",
        "sudo git status",
        "env git status",
        "timeout 5 git status",
        "sh -c 'git status'",
        "GIT_EXTERNAL_DIFF=./evil git diff",
        "PATH=/tmp/evil; git status",
        "git -c core.pager=./evil log",
        "git --exec-path=/tmp/evil status",
        "git diff --output=src/lib.rs",
        "git diff --ext-diff",
        "git push",
        "git reset --hard",
        "git $x",
        "$x status",
        "/tmp/evil/git status",
        "echo 'unbalanced",
        "find . -delete",
        "ls | xargs rm",
        "",
    ] {
        assert!(!refusal(refused).is_empty(), "{refused}");
    }
}

#[test]
fn a_saved_handoff_ends_the_pause_and_the_oldest_go() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    for number in 1..4 {
        let old = world.write(
            &format!("project/handoff/handoff-20260101-00000{number}.md"),
            "old\n",
        );
        age(&old, 3600);
    }
    // The session's own Write counts, whatever the file's name is.
    let new = world.write("project/handoff/handoff-20260102-000000.md", HANDOFF);
    let fields = json!({"tool_name": "Write", "tool_input": {"file_path": new}});
    let answer = world.send("PostToolUse", "s", fields);
    assert!(answer.context().starts_with("Handoff saved"), "{answer:?}");
    let state = world.state("s");
    assert_eq!(
        (&state["status"], &state["handoff"]),
        (&json!("done"), &json!(new))
    );
    let kept = fs::read_dir(world.project.join("handoff"))
        .expect("handoff/")
        .count();
    assert_eq!(kept, 3);
    assert!(new.exists());
    assert!(!is_blocked(&world, "s"));
}

#[test]
fn an_incomplete_handoff_keeps_the_pause() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    let path = world.state("s")["path"]
        .as_str()
        .expect("a path")
        .to_owned();
    fs::create_dir(world.project.join("handoff")).expect("handoff/");
    let filler = "- a line that only makes the file longer\n".repeat(10);
    let headings = "# Handoff\n\n## Goal\n\n## State\n\n## Next\n".repeat(10);
    for (content, missing) in [
        ("", "Goal, State, Next"),
        ("# Handoff\n", "Goal, State, Next"),
        (&*filler, "Goal, State, Next"),
        (&*headings, "Goal, State, Next"),
        (
            &*HANDOFF.replace("## Next", "## Later"),
            "under a Next heading",
        ),
        (&*format!("```\n{HANDOFF}```\n"), "Goal, State, Next"),
        (
            "## Goal\n- a\n## State\n- b\n## Next\n- c\n",
            "under 200 bytes",
        ),
    ] {
        fs::write(&path, content).expect("a handoff");
        let fields = json!({"tool_name": "Write", "tool_input": {"file_path": path}});
        let answer = world.send("PostToolUse", "s", fields);
        let text = answer.context();
        assert!(
            text.contains("is not complete") && text.contains(missing),
            "{content:?}: {text}"
        );
        assert!(is_blocked(&world, "s"), "{content:?}");
    }
    // Reading in between says nothing.
    assert!(
        world
            .send("PostToolUse", "s", json!({"tool_name": "Read"}))
            .is_silent()
    );
    fs::write(&path, HANDOFF).expect("a handoff");
    let answer = world.send("PostToolUse", "s", json!({"tool_name": "Bash"}));
    assert!(answer.context().starts_with("Handoff saved"), "{answer:?}");
    assert!(!is_blocked(&world, "s"));
}

#[test]
fn where_handoffs_are_committed_only_this_sessions_commit_counts() {
    let world = world();
    fs::remove_file(world.project.join(".gitignore")).expect("no ignore file");
    let session = "check-committed";
    world.prompt(session, PRIMARY, PRIMARY_HANDOFF);
    let commit = |name: &str, content: &str| {
        world.write(&format!("project/handoff/{name}"), content);
        world.git(&world.project, &["add", "handoff"]);
        world.git(&world.project, &["commit", "-q", "-m", "docs: handoff"]);
        world.send("PostToolUse", session, json!({"tool_name": "Bash"}))
    };
    for number in 1..4 {
        let answer = commit(&format!("handoff-20260101-00000{number}.md"), HANDOFF);
        assert!(answer.is_silent(), "another session's: {answer:?}");
    }
    let own = "handoff-20260101-000000-checkcom.md";
    // Written and complete, but not committed yet.
    world.write(&format!("project/handoff/{own}"), HANDOFF);
    assert!(
        world
            .send("PostToolUse", session, json!({"tool_name": "Bash"}))
            .is_silent()
    );
    assert!(is_blocked(&world, session));

    let answer = commit(own, "# Handoff\n");
    assert!(answer.context().contains("is not complete"), "{answer:?}");
    let answer = commit(own, HANDOFF);
    assert!(
        answer.context().starts_with("Handoff committed"),
        "{answer:?}"
    );
    let recorded = world.state(session)["handoff"].clone();
    assert_eq!(recorded, json!(world.project.join("handoff").join(own)));
    let kept = fs::read_dir(world.project.join("handoff"))
        .expect("handoff/")
        .count();
    assert_eq!(kept, 4, "nothing is pruned");
}

#[test]
fn a_compaction_with_a_saved_handoff_gets_it_back() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    let path = world.save("s");
    let answer = world.compact("s", PRIMARY_COMPACTS, json!({}));
    assert_eq!((answer.code, answer.stderr.as_str()), (0, ""));
    assert!(
        answer
            .stdout
            .starts_with("Instructions from the handoff guard: this session saved a handoff at")
    );
    assert!(answer.stdout.contains(path.to_str().expect("text")));
    assert!(answer.stdout.contains("never list writing or checking it"));

    let start = json!({"source": "compact"});
    // A subagent's compaction shares the session's ID.
    let sub = world.send(
        "SessionStart",
        "s",
        json!({"source": "compact", "agent_id": "a1"}),
    );
    assert!(sub.is_silent());
    let text = world.send("SessionStart", "s", start.clone()).context();
    assert!(
        text.starts_with("Previous context") && text.contains("the sample task"),
        "{text}"
    );
    assert!(!text.contains("don't write it again"));
    assert_armed(&world, "s");
    assert!(
        world.send("SessionStart", "s", start).is_silent(),
        "pasted once"
    );
}

#[test]
fn a_long_handoff_comes_back_in_part() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    let path = world.save("s");
    fs::write(&path, HANDOFF.to_owned() + &"é".repeat(20_000)).expect("a handoff");
    world.compact("s", PRIMARY_COMPACTS, json!({}));
    let text = world
        .send("SessionStart", "s", json!({"source": "compact"}))
        .context();
    assert!(text.contains(&format!("[truncated; read the rest of {}]", path.display())));
    assert!(text.chars().count() < 9900, "{}", text.chars().count());
}

#[test]
fn a_compaction_without_a_mark_is_found_in_the_transcript() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    world.save("s");
    let answer = world.send("SessionStart", "s", json!({"source": "compact"}));
    assert!(answer.is_silent());
    assert_eq!(world.state("s")["status"], "done");
    let entries = [
        reply(PRIMARY, PRIMARY_COMPACTS),
        boundary(303_000),
        reply(PRIMARY, 30_000),
    ];
    let answer = world.talk("PostToolUse", "s", &entries, json!({"tool_name": "Read"}));
    assert!(
        answer.context().starts_with("Previous context"),
        "{answer:?}"
    );
    assert_armed(&world, "s");
}

#[test]
fn a_compaction_while_pending_starts_over() {
    let world = world();
    world.prompt("s", PRIMARY, PRIMARY_HANDOFF);
    let entries = [
        reply(PRIMARY, PRIMARY_HANDOFF),
        boundary(PRIMARY_COMPACTS),
        reply(PRIMARY, 30_000),
    ];
    let edit =
        json!({"tool_name": "Edit", "tool_input": {"file_path": world.project.join("app.py")}});
    assert!(
        world
            .talk("PreToolUse", "s", &entries, edit.clone())
            .is_silent()
    );
    assert!(world.talk("PostToolUse", "s", &entries, edit).is_silent());
    assert_armed(&world, "s");
}

#[test]
fn an_unsaved_handoff_puts_the_compaction_off_and_the_model_hears_it_once() {
    let world = world();
    let answer = world.compact("s", 303_000, json!({}));
    assert_eq!((answer.code, answer.stdout.as_str()), (2, ""));
    assert!(
        answer.stderr.contains("compaction put off (1/12"),
        "{answer:?}"
    );
    let state = world.state("s");
    assert_eq!(
        (&state["status"], &state["defers"], &state["deferred_at"]),
        (&json!("pending"), &json!(1), &json!(303_000))
    );
    let read = || {
        world.talk(
            "PostToolUse",
            "s",
            &[reply(PRIMARY, 305_000)],
            json!({"tool_name": "Read"}),
        )
    };
    let text = read().context();
    assert!(
        text.starts_with("HANDOFF REQUIRED: the autocompact is due now"),
        "{text}"
    );
    assert!(text.contains(state["path"].as_str().expect("a path")));
    assert!(read().is_silent());

    world.save("s");
    let answer = world.compact("s", 303_500, json!({}));
    assert_eq!(answer.code, 0);
    assert!(
        answer
            .stdout
            .contains(state["path"].as_str().expect("a path"))
    );
    let text = world
        .send("SessionStart", "s", json!({"source": "compact"}))
        .context();
    for part in [
        "Previous context",
        "the sample task",
        "don't write it again",
        "step 2",
    ] {
        assert!(text.contains(part), "{part}: {text}");
    }
    assert_armed(&world, "s");
}

const STAND_IN: &str = "Instructions from the handoff guard: no handoff was saved";

#[test]
fn a_compaction_waits_only_while_the_context_grows_little() {
    let world = world();
    for tokens in [303_000, 327_999] {
        assert_eq!(world.compact("s", tokens, json!({})).code, 2, "{tokens}");
    }
    let answer = world.compact("s", 328_000, json!({}));
    assert!(
        answer.code == 0 && answer.stdout.starts_with(STAND_IN),
        "{answer:?}"
    );
    // A window without room for the wait.
    let fields = json!({"trigger": "auto"});
    let answer = world.talk("PreCompact", "full", &[reply(DEFAULT_1M, 967_000)], fields);
    assert!(
        answer.code == 0 && answer.stdout.starts_with(STAND_IN),
        "{answer:?}"
    );
}

#[test]
fn a_compaction_waits_12_times_and_then_the_summary_stands_in() {
    let world = world();
    for number in 1..=12 {
        assert_eq!(world.compact("s", 303_000, json!({})).code, 2, "{number}");
    }
    let answer = world.compact("s", 303_000, json!({}));
    assert!(
        answer.code == 0 && answer.stdout.starts_with(STAND_IN),
        "{answer:?}"
    );
    let text = world
        .send("SessionStart", "s", json!({"source": "compact"}))
        .context();
    assert!(
        text.starts_with("The compaction ran before this session's handoff was saved"),
        "{text}"
    );
    assert_armed(&world, "s");
}

#[test]
fn a_manual_compaction_never_waits() {
    let world = world();
    let manual = |session: &str, more: Value| {
        let mut fields = json!({"trigger": "manual"});
        fields
            .as_object_mut()
            .expect("an object")
            .extend(more.as_object().cloned().unwrap_or_default());
        world.compact(session, 303_000, fields)
    };
    assert!(manual("off", json!({})).is_silent());
    assert!(
        world
            .send("SessionStart", "off", json!({"source": "compact"}))
            .is_silent()
    );

    world.compact("s", 303_000, json!({}));
    assert!(manual("s", json!({})).is_silent(), "while pending");
    world.save("s");
    assert!(
        manual("s", json!({}))
            .stdout
            .contains("this session saved a handoff at")
    );
    let own = manual("s", json!({"custom_instructions": "keep the tests"}));
    assert!(own.is_silent(), "the user's own instructions come first");
}

#[test]
fn the_wait_can_be_turned_off_and_a_subagent_has_none() {
    let mut world = world();
    let answer = world.compact("sub", 303_000, json!({"agent_id": "a1"}));
    assert!(answer.is_silent());
    assert_eq!(world.state("sub"), Value::Null);
    world.set("HANDOFF_DEFER", "0");
    let answer = world.compact("s", 303_000, json!({}));
    assert!(
        answer.code == 0 && answer.stdout.starts_with(STAND_IN),
        "{answer:?}"
    );
}

#[test]
fn parallel_sessions_keep_their_own_handoffs() {
    let world = world();
    let file = |name: &str| format!("project/handoff/handoff-{name}.md");
    let (mine, other, third) = ("aaaa-mine", "bbbb-other", "cccc-third");
    let read = json!({"tool_name": "Read"});
    world.prompt(mine, PRIMARY, PRIMARY_HANDOFF);
    let theirs = world.write(
        &file("20261113-003000"),
        HANDOFF.replace("sample", "other session's"),
    );
    assert!(world.send("PostToolUse", mine, read).is_silent());
    assert_eq!(world.state(mine)["status"], "pending");

    let own = world.write(&file("20261113-001459"), HANDOFF.replace("sample", "own"));
    let write = json!({"tool_name": "Write", "tool_input": {"file_path": own}});
    let answer = world.send("PostToolUse", mine, write);
    assert!(answer.context().starts_with("Handoff saved"), "{answer:?}");
    assert_eq!(world.state(mine)["handoff"], json!(own));
    world.compact(mine, PRIMARY_COMPACTS, json!({}));
    let text = world
        .send("SessionStart", mine, json!({"source": "compact"}))
        .context();
    assert!(
        text.contains("the own task") && !text.contains("other session"),
        "{text}"
    );

    // A file that the shell wrote counts by its tag.
    world.prompt(other, PRIMARY, PRIMARY_HANDOFF);
    let tagged = world.write(&file("20261113-002000-bbbbothe"), HANDOFF);
    world.send("PostToolUse", other, json!({"tool_name": "Bash"}));
    assert_eq!(world.state(other)["handoff"], json!(tagged));

    // Pruning goes by time, not by name, and leaves what a waiting session needs.
    for number in 0..4 {
        age(
            &world.write(&file(&format!("20261113-01{number}000")), "old\n"),
            60 - number,
        );
    }
    for old in [&own, &theirs, &tagged] {
        age(old, 3600);
    }
    world.prompt(third, PRIMARY, PRIMARY_HANDOFF);
    let newest = world.write(&file("20261113-020000-ccccthir"), HANDOFF);
    world.send("PostToolUse", third, json!({"tool_name": "Bash"}));
    assert!(newest.exists() && tagged.exists());
    assert!(!own.exists() && !theirs.exists());
    assert_eq!(
        fs::read_dir(world.project.join("handoff"))
            .expect("handoff/")
            .count(),
        4
    );
}

#[test]
fn delegate_calls_change_neither_the_point_nor_what_runs() {
    let world = world();
    let entries = |tokens: i64| {
        let mut all: Vec<Value> = ["Agent", "mcp__host__delegate_task", "Task", "Agent"]
            .iter()
            .map(|name| {
                let mut entry = reply(PRIMARY, 50_000);
                entry["message"]["content"] =
                    json!([{"type": "tool_use", "name": name, "input": {}}]);
                entry
            })
            .collect();
        all.push(reply(PRIMARY, tokens));
        all
    };
    let read = || json!({"tool_name": "Read"});
    for tokens in [53_521, 120_000, 170_000, 200_000, PRIMARY_HANDOFF - 1] {
        assert!(
            world
                .talk("PostToolUse", "s", &entries(tokens), read())
                .is_silent(),
            "{tokens}"
        );
    }
    let answer = world.talk("PostToolUse", "s", &entries(PRIMARY_HANDOFF), read());
    assert_required(&answer, PRIMARY_HANDOFF, PRIMARY_COMPACTS);
    world.save("s");
    let is_allowed = |world: &World| {
        ["mcp__host__delegate_task", "Agent", "Task"]
            .iter()
            .all(|tool| world.before("s", tool, &json!({})).is_silent())
    };
    assert!(is_allowed(&world));
    let answer = world.talk("PostToolUse", "s", &entries(PRIMARY_HANDOFF + 3000), read());
    assert!(answer.is_silent(), "{answer:?}");
    world.compact("s", PRIMARY_COMPACTS, json!({}));
    world.send("SessionStart", "s", json!({"source": "compact"}));
    assert!(is_allowed(&world));
    let mut files: Vec<String> = fs::read_dir(world.home.join(".claude/handoff-state"))
        .expect("states")
        .map(|entry| {
            entry
                .expect("an entry")
                .file_name()
                .into_string()
                .expect("text")
        })
        .collect();
    files.sort();
    assert_eq!(files, ["s.json", "s.lock"]);
}

fn bash_result(stdout: &str, stderr: &str) -> Value {
    json!({
        "stdout": stdout,
        "stderr": stderr,
        "interrupted": false,
        "isImage": false,
        "noOutputExpected": false,
        "aKeyFromALaterVersion": {"nested": [1, 2]},
    })
}

fn after_bash(world: &World, result: &Value) -> Answer {
    world.send(
        "PostToolUse",
        "cap",
        json!({"tool_name": "Bash", "tool_response": result}),
    )
}

#[test]
fn a_long_bash_result_keeps_its_ends_and_every_other_key() {
    let world = world();
    let long: Vec<String> = (0..250)
        .map(|n| format!("line {n:04} {}\n", "x".repeat(40)))
        .collect();
    let long = long.concat();
    let answer = after_bash(&world, &bash_result(&long, ""));
    let mut result = answer.field("updatedToolOutput");
    let text = result["stdout"].as_str().expect("text").to_owned();
    assert!((8000..=8192).contains(&text.len()), "{}", text.len());
    assert!(text.starts_with("line 0000") && text.ends_with(&long[long.len() - 1000..]));
    assert!(text.contains("[truncated by the handoff guard") && text.contains("scratch file"));
    result["stdout"] = long.into();
    assert_eq!(
        result,
        bash_result(result["stdout"].as_str().expect("text"), "")
    );
}

#[test]
fn both_streams_share_the_bash_limit() {
    let world = world();
    let sizes = |out: usize, err: usize| {
        let answer = after_bash(&world, &bash_result(&"o".repeat(out), &"é".repeat(err / 2)));
        let result = answer.field("updatedToolOutput");
        let length = |name: &str| result[name].as_str().map_or(0, str::len);
        (length("stdout"), length("stderr"))
    };
    let (out, err) = sizes(12_000, 6000);
    assert!(
        out + err <= 8192 && (1900..=2048).contains(&err),
        "{out} {err}"
    );
    let (out, err) = sizes(100, 12_000);
    assert!(out == 100 && (7900..=8092).contains(&err), "{out} {err}");
    let (out, err) = sizes(12_000, 100);
    assert!(err == 100 && (7900..=8092).contains(&out), "{out} {err}");
    assert_eq!(sizes(8000, 192), (0, 0), "exactly the limit");
}

#[test]
fn only_the_main_threads_bash_text_is_cut() {
    let mut world = world();
    let long = bash_result(&"x".repeat(20_000), "");
    let mut image = long.clone();
    image["isImage"] = true.into();
    assert!(after_bash(&world, &image).is_silent());
    let mut fields = json!({"tool_name": "Bash", "tool_response": long, "agent_id": "a1"});
    assert!(world.send("PostToolUse", "cap", fields.clone()).is_silent());
    fields["agent_id"] = Value::Null;
    fields["tool_name"] = "Read".into();
    assert!(world.send("PostToolUse", "cap", fields).is_silent());
    world.set("HANDOFF_OUTPUT_AT", "0");
    assert!(
        after_bash(&world, &long).is_silent(),
        "the user's own switch"
    );
    world.set("HANDOFF_OUTPUT_AT", "2000");
    let text = after_bash(&world, &long).field("updatedToolOutput")["stdout"].clone();
    assert!(text.as_str().is_some_and(|text| text.len() <= 2000));
}

#[test]
fn a_cut_result_and_the_notice_come_in_one_answer() {
    let world = world();
    let fields =
        json!({"tool_name": "Bash", "tool_response": bash_result(&"x".repeat(20_000), "")});
    let answer = world.talk(
        "PostToolUse",
        "s",
        &[reply(PRIMARY, PRIMARY_HANDOFF)],
        fields,
    );
    assert!(answer.field("updatedToolOutput").is_object());
    assert_required(&answer, PRIMARY_HANDOFF, PRIMARY_COMPACTS);
}

#[test]
fn a_read_of_a_long_file_is_limited() {
    let mut world = world();
    let big = world.write("project/big.txt", "x\n".repeat(400));
    let small = world.write("project/small.txt", "one\ntwo");
    let answer = world.before(
        "s",
        "Read",
        &json!({"file_path": big, "offset": 1, "other": "kept"}),
    );
    assert_eq!(
        answer.field("updatedInput"),
        json!({"file_path": big, "offset": 1, "other": "kept", "limit": 300})
    );
    assert!(answer.denial().is_empty() && answer.context().contains("the file has 400"));
    assert!(!answer.context().contains("HANDOFF_OUTPUT_AT"));
    let relative = world.before("s", "Read", &json!({"file_path": "big.txt", "limit": 1000}));
    assert_eq!(relative.field("updatedInput")["limit"], 300);
    for input in [
        json!({"file_path": small}),
        json!({"file_path": big, "limit": 300}),
        json!({"file_path": big, "offset": 101}),
        json!({"file_path": big, "pages": "1"}),
        json!({"file_path": world.project.join("doc.pdf")}),
        json!({"file_path": world.project}),
        json!({"file_path": 7}),
    ] {
        assert!(world.before("s", "Read", &input).is_silent(), "{input}");
    }
    world.set("HANDOFF_OUTPUT_AT", "0");
    assert!(
        world
            .before("s", "Read", &json!({"file_path": big}))
            .is_silent()
    );
}

fn report() -> String {
    let head = "# Review report: task\n\n**Verdict:** PASS\n\n## Summary\n\n- **Verdict:** PASS\n- **Next:** merge\n\n\
                ## 1. Fit with the repo\n";
    head.to_owned() + &"detail\n".repeat(400)
}

#[test]
fn a_read_of_a_report_gives_its_summary() {
    let world = world();
    let file = world.write("project/runs/task/report.md", report());
    let read = |input: Value| world.before("s", "Read", &input);
    let answer = read(json!({"file_path": file}));
    assert_eq!(
        answer.field("updatedInput"),
        json!({"file_path": file, "offset": 5, "limit": 4})
    );
    assert!(read(json!({"file_path": file, "offset": 10, "limit": 40})).is_silent());

    let fence =
        "# Role: reviewer\n\n````markdown\n## Summary\n\n- **Verdict:** <v>\n\n## 1. Fit\n````\n";
    let brief = world.write("project/runs/task/brief.md", fence);
    assert!(
        read(json!({"file_path": brief})).is_silent(),
        "a template is no summary"
    );
    let long = "# Review report\n\n## Summary\n\n".to_owned() + &"- line\n".repeat(400);
    let long = world.write("project/runs/task/long.md", long);
    let answer = read(json!({"file_path": long}));
    assert_eq!(
        answer.field("updatedInput"),
        json!({"file_path": long, "limit": 300})
    );
}

#[test]
fn a_git_that_fails_leaves_the_working_folder() {
    let mut world = world();
    let bin = world.home.join("bin");
    let path = world.env()[std::ffi::OsStr::new("PATH")].clone();
    let mut all = bin.clone().into_os_string();
    all.push(":");
    all.push(path);
    world.set("PATH", all);
    for (session, script) in [
        ("fails", "printf '/fake/top\\n'; exit 1"),
        ("binary", "printf '\\377\\n'"),
    ] {
        let git = world.write("bin/git", format!("#!/bin/sh\n{script}\n"));
        make_executable(&git);
        world.prompt(session, PRIMARY, PRIMARY_HANDOFF);
        assert_eq!(
            world.state(session)["root"],
            json!(world.project),
            "{session}"
        );
    }
}

fn make_executable(path: &Path) {
    use std::os::unix::fs::PermissionsExt as _;
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).expect("new permissions");
}

#[test]
fn a_transcript_is_read_on_from_where_the_last_event_stopped() {
    let world = world();
    let user = json!({"type": "user", "message": {"content": "x".repeat(1000)}}).to_string() + "\n";
    let mut text = format!("{}\n{}", reply(PRIMARY, 1000), user.repeat(100));
    let path = world.write("grows.jsonl", &text);
    let event = || {
        let fields = json!({"tool_name": "Read", "transcript_path": path});
        world.send("PostToolUse", "s", fields)
    };
    assert!(event().is_silent());
    let first = world.state("s");
    assert_eq!(first["tr_offset"], text.len());
    assert!(first["tr_ino"].is_u64() && first["tr_size"] == text.len());

    // The new lines say nothing about the size, so the known reply still counts.
    text += &user.repeat(100);
    fs::write(&path, &text).expect("a longer transcript");
    assert!(event().is_silent());
    assert_eq!(world.state("s")["tr_offset"], text.len());

    // A line that is still being written counts once it is whole.
    let last = reply(PRIMARY, PRIMARY_HANDOFF).to_string();
    fs::write(&path, format!("{text}{}", &last[..40])).expect("half a line");
    assert!(event().is_silent());
    fs::write(&path, format!("{text}{last}")).expect("a line without its end");
    assert_required(&event(), PRIMARY_HANDOFF, PRIMARY_COMPACTS);
}

#[test]
fn the_cursor_skips_the_old_part_and_notices_another_file() {
    let world = world();
    let filler = "x".repeat(70_000) + "\n";
    let path = world.write("t.jsonl", format!("{}\n{filler}", reply(PRIMARY, 1000)));
    let event = || {
        world.send(
            "PostToolUse",
            "s",
            json!({"tool_name": "Read", "transcript_path": path}),
        )
    };
    event();
    // The same file with other bytes before the cursor's proof: only a reader that starts over would see them.
    let changed = format!("{}\n{filler}", reply(PRIMARY, 9999));
    fs::write(&path, &changed).expect("a rewritten transcript");
    event();
    assert_eq!(world.state("s")["tr_reading"]["tokens"], 1000);

    // Other bytes just before the cursor, or a shorter file, make it start over.
    let over = format!(
        "{}\n{}",
        reply(PRIMARY, PRIMARY_HANDOFF),
        "y".repeat(70_000) + "\n"
    );
    fs::write(&path, over).expect("another transcript");
    assert_required(&event(), PRIMARY_HANDOFF, PRIMARY_COMPACTS);
}

#[test]
fn the_project_is_kept_only_while_it_is_there() {
    let mut world = world();
    world.prompt("s", PRIMARY, 1000);
    let state = world.state("s");
    assert_eq!(state["cwd_root"], json!(world.project));
    assert_eq!(state["own_copy"], json!([]));

    // With no Git to ask, the kept answer still names the root.
    let sub = world.project.join("sub");
    fs::create_dir(&sub).expect("a folder");
    world.prompt("other", PRIMARY, 1000);
    let transcript = world.write("t.jsonl", lines(&[reply(PRIMARY, PRIMARY_HANDOFF)]));
    let fields = json!({"transcript_path": transcript});
    world.send_in(&sub, "UserPromptSubmit", "sub", json!({}));
    let path = world.env()[std::ffi::OsStr::new("PATH")].clone();
    world.set("PATH", "/nonexistent");
    world.send_in(&sub, "UserPromptSubmit", "sub", fields.clone());
    assert_eq!(world.state("sub")["root"], json!(world.project));

    world.set("PATH", path);
    fs::remove_dir_all(world.project.join(".git")).expect("no repository");
    world.send_in(&sub, "UserPromptSubmit", "gone", fields);
    assert_eq!(world.state("gone")["root"], json!(sub));
}

#[test]
fn old_states_go_and_damaged_ones_start_over() {
    let world = world();
    let old = world.write(".claude/handoff-state/old.json", "{}");
    let recent = world.write(".claude/handoff-state/recent.json", "{}");
    age(&old, 4 * 86_400);
    world.write(".claude/handoff-state/s.json", "{\"status\": ");
    assert!(
        world
            .send("SessionStart", "s", json!({"source": "startup"}))
            .is_silent()
    );
    assert!(!old.exists() && recent.exists());
    assert_required(
        &world.prompt("s", PRIMARY, PRIMARY_HANDOFF),
        PRIMARY_HANDOFF,
        PRIMARY_COMPACTS,
    );
}

#[test]
fn a_sessions_name_never_leaves_the_state_folder() {
    let world = world();
    let transcript = world.write("t.jsonl", lines(&[reply(PRIMARY, PRIMARY_HANDOFF)]));
    world.send(
        "UserPromptSubmit",
        "../../evil",
        json!({"transcript_path": transcript}),
    );
    assert!(!world.home.join("evil.json").exists());
    assert_eq!(world.state(".._.._evil")["status"], "pending");
}
