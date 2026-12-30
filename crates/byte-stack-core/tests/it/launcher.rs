//! `launch.sh` and its Rust twin find the same program.

use std::fs;
use std::os::unix::fs::{PermissionsExt as _, symlink};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use byte_stack_core::launcher::{Tool, find_bmode_dir, find_tool, platform};
use byte_stack_core::proc::EnvMap;

use crate::common::Temp;

const BMODE: &str = "plugins/byte-stack/skills/bmode";
const OTHER: &str = "plugins/byte-stack/skills/extract-assets";

fn shipped(skill: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .join(skill)
        .join("bin/launch.sh")
}

/// A checkout with the two launchers and no program.
fn checkout() -> Temp {
    let repo = Temp::new();
    for skill in [BMODE, OTHER] {
        repo.write(&format!("{skill}/SKILL.md"), "# Skill\n");
        let copy = repo.write(&format!("{skill}/bin/launch.sh"), "");
        fs::copy(shipped(skill), copy).unwrap();
    }
    repo.write("plugins/byte-stack/.claude-plugin/plugin.json", "{}");
    repo.write("crates/byte-stack-core/Cargo.toml", "");
    repo
}

/// Adds a program that prints its own place, the two folders it got and its arguments.
fn program(repo: &Temp, name: &str) -> PathBuf {
    let path = repo.write(
        name,
        "#!/bin/sh\nprintf '%s\\n' \"$0\" \"${BYTE_STACK_PLUGIN_ROOT-unset}\" \"${BYTE_STACK_BMODE_DIR-unset}\" \"$@\"\n",
    );
    fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
    path
}

fn env(repo: &Temp, extra: &[(&str, &str)]) -> EnvMap {
    let path = format!("{}:/usr/bin:/bin", repo.path().join("path bin").display());
    let mut env = EnvMap::from([
        ("PATH".into(), path.into()),
        ("BYTE_STACK_PLUGIN_ROOT".into(), "/stale".into()),
    ]);
    env.extend(
        extra
            .iter()
            .map(|&(name, value)| (name.into(), value.into())),
    );
    env
}

fn launch(script: &Path, cwd: &Path, args: &[&str], env: &EnvMap) -> Output {
    Command::new("/bin/sh")
        .arg(script)
        .args(args)
        .current_dir(cwd)
        .env_clear()
        .envs(env)
        .output()
        .unwrap()
}

fn lines(output: &Output) -> Vec<String> {
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .map(str::to_owned)
        .collect()
}

#[test]
fn the_copies_are_the_same_and_can_run() {
    assert_eq!(
        fs::read(shipped(BMODE)).unwrap(),
        fs::read(shipped(OTHER)).unwrap()
    );
    for skill in [BMODE, OTHER] {
        assert_eq!(
            fs::metadata(shipped(skill)).unwrap().permissions().mode() & 0o111,
            0o111
        );
    }
}

#[test]
fn both_look_in_the_same_order() {
    let repo = checkout();
    let bmode = repo.path().join(BMODE);
    let committed = format!("{BMODE}/bin/{}", platform().expect("a named platform"));
    // From the last place to the first. Each new program hides the ones before it.
    for folder in [
        "path bin",
        "target/debug",
        "target/release",
        committed.as_str(),
        "override",
    ] {
        for tool in [Tool::Cli, Tool::Hook] {
            let expected = program(&repo, &format!("{folder}/{}", tool.name()));
            let named = expected.to_str().unwrap();
            let extra = [(tool.override_var(), named)];
            let env = env(&repo, if folder == "override" { &extra } else { &[] });
            assert_eq!(
                find_tool(tool, Some(&bmode), &env).unwrap().as_ref(),
                Some(&expected)
            );
            for skill in [BMODE, OTHER] {
                let script = repo.path().join(skill).join("bin/launch.sh");
                let output = launch(
                    &script,
                    Path::new("/"),
                    &[tool.name(), "a b", "*", ""],
                    &env,
                );
                let plugin = repo.path().join("plugins/byte-stack");
                let expected = [
                    named,
                    plugin.to_str().unwrap(),
                    bmode.to_str().unwrap(),
                    "a b",
                    "*",
                    "",
                ];
                assert_eq!(lines(&output), expected, "{folder} {output:?}");
            }
        }
    }
}

#[test]
fn a_wrong_override_never_falls_back() {
    let repo = checkout();
    let bmode = repo.path().join(BMODE);
    program(&repo, "path bin/byte-stack");
    program(&repo, "path bin/byte-stack-hook");
    let plain = repo.write("plain", "#!/bin/sh\n");
    let script = bmode.join("bin/launch.sh");
    for bad in [
        plain.to_str().unwrap(),
        repo.path().to_str().unwrap(),
        "/absent",
        "plugins",
        "path bin/byte-stack",
    ] {
        for (tool, code) in [(Tool::Cli, 126), (Tool::Hook, 1)] {
            let env = env(&repo, &[(tool.override_var(), bad)]);
            find_tool(tool, Some(&bmode), &env).unwrap_err();
            let output = launch(&script, repo.path(), &[tool.name()], &env);
            assert_eq!(
                (output.status.code(), output.stdout.len()),
                (Some(code), 0),
                "{bad}"
            );
            assert!(
                !String::from_utf8_lossy(&output.stderr).contains(bad),
                "the message repeats no value"
            );
        }
    }
}

#[test]
fn a_missing_program_stops_the_tool_and_not_the_host() {
    let repo = checkout();
    let script = repo.path().join(BMODE).join("bin/launch.sh");
    let env = env(&repo, &[]);
    let output = launch(&script, repo.path(), &["byte-stack"], &env);
    assert_eq!(output.status.code(), Some(127));
    assert!(String::from_utf8_lossy(&output.stderr).contains("cargo install --locked"));
    let output = launch(&script, repo.path(), &["byte-stack-hook"], &env);
    assert_eq!((output.status.code(), output.stderr.len()), (Some(0), 0));
    assert_eq!(
        launch(&script, repo.path(), &["touch", "made"], &env)
            .status
            .code(),
        Some(2)
    );
    assert_eq!(
        find_tool(Tool::Cli, Some(&repo.path().join(BMODE)), &env).unwrap(),
        None
    );
}

#[test]
fn neighbours_are_not_taken_for_the_program() {
    let repo = checkout();
    let bmode = repo.path().join(BMODE);
    let committed = format!("{BMODE}/bin/{}", platform().unwrap());
    // A folder, a file that can't run, another platform's program, and one in the current folder.
    fs::create_dir_all(repo.path().join(&committed).join("byte-stack")).unwrap();
    repo.write("target/release/byte-stack", "");
    program(&repo, &format!("{BMODE}/bin/plan9-mips/byte-stack"));
    program(&repo, "byte-stack");
    for path in ["", ":", ".", "::.:relative"] {
        let env = EnvMap::from([("PATH".into(), path.into())]);
        assert_eq!(find_tool(Tool::Cli, Some(&bmode), &env).unwrap(), None);
        let output = launch(
            &bmode.join("bin/launch.sh"),
            repo.path(),
            &["byte-stack"],
            &env,
        );
        assert_eq!(output.status.code(), Some(127), "{path:?} {output:?}");
    }
    // Four folders up from an install that is no checkout, a build of something else does not count.
    fs::remove_file(repo.path().join("crates/byte-stack-core/Cargo.toml")).unwrap();
    program(&repo, "target/debug/byte-stack");
    assert_eq!(
        find_tool(Tool::Cli, Some(&bmode), &env(&repo, &[])).unwrap(),
        None
    );
    assert_eq!(
        launch(
            &bmode.join("bin/launch.sh"),
            repo.path(),
            &["byte-stack"],
            &env(&repo, &[])
        )
        .status
        .code(),
        Some(127)
    );
}

#[test]
fn a_symlink_leads_to_the_real_skill() {
    let repo = checkout();
    let bmode = repo.path().join(BMODE);
    let expected = program(
        &repo,
        &format!("{BMODE}/bin/{}/byte-stack", platform().unwrap()),
    );
    fs::create_dir(repo.path().join("links")).unwrap();
    symlink(
        format!("../{BMODE}/bin/launch.sh"),
        repo.path().join("links/one"),
    )
    .unwrap();
    symlink("one", repo.path().join("links/two")).unwrap();
    symlink(&bmode, repo.path().join("links/bmode")).unwrap();
    for script in ["links/two", "links/bmode/bin/launch.sh"] {
        let output = launch(
            Path::new(script),
            repo.path(),
            &["byte-stack"],
            &env(&repo, &[]),
        );
        assert_eq!(lines(&output)[0], expected.to_str().unwrap(), "{script}");
    }
}

#[test]
fn a_skill_that_is_installed_alone_uses_path() {
    let folder = Temp::new();
    folder.write("skills/extract-assets/SKILL.md", "# Skill\n");
    let script = folder.write(
        "skills/extract-assets/bin/launch.sh",
        fs::read(shipped(OTHER)).unwrap(),
    );
    let expected = program(&folder, "path bin/byte-stack");
    let output = launch(
        &script,
        folder.path(),
        &["byte-stack"],
        &env(&folder, &[("BYTE_STACK_BMODE_DIR", "/stale")]),
    );
    assert_eq!(
        lines(&output),
        [expected.to_str().unwrap(), "unset", "unset"],
        "{output:?}"
    );
}

#[test]
fn a_running_program_finds_its_skill() {
    let repo = checkout();
    let bmode = repo.path().join(BMODE);
    let none = EnvMap::new();
    for exe in [
        format!("{BMODE}/bin/linux-x86_64/byte-stack"),
        "target/release/byte-stack".to_owned(),
    ] {
        assert_eq!(
            find_bmode_dir(&none, &repo.path().join(&exe)),
            Some(bmode.clone()),
            "{exe}"
        );
    }
    assert_eq!(
        find_bmode_dir(&none, Path::new("/usr/local/bin/byte-stack")),
        None
    );
    let passed = |dir: &Path| {
        find_bmode_dir(
            &EnvMap::from([("BYTE_STACK_BMODE_DIR".into(), dir.into())]),
            Path::new("/x"),
        )
    };
    assert_eq!(passed(&bmode), Some(bmode.clone()));
    for bad in [repo.path(), Path::new("skills/bmode"), Path::new("")] {
        assert_eq!(passed(bad), None);
    }
}

#[test]
fn a_symlink_without_a_folder_leads_to_the_real_skill() {
    let repo = checkout();
    for skill in [BMODE, OTHER] {
        let expected = program(
            &repo,
            &format!("{BMODE}/bin/{}/byte-stack", platform().unwrap()),
        );
        let cwd = repo.path().join(format!("cwd-{}", skill.len()));
        fs::create_dir(&cwd).unwrap();
        symlink(format!("../{skill}/bin/launch.sh"), cwd.join("run")).unwrap();
        symlink("run", cwd.join("again")).unwrap();
        symlink(
            repo.path().join(skill).join("bin/launch.sh"),
            cwd.join("whole"),
        )
        .unwrap();
        for script in ["run", "again", "whole", "./run"] {
            let output = launch(Path::new(script), &cwd, &["byte-stack"], &env(&repo, &[]));
            assert_eq!(
                lines(&output)[0],
                expected.display().to_string(),
                "{script}"
            );
        }
    }
}
