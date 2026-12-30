//! Program calls that end, and that never run a program from the current folder.

use std::ffi::OsStr;
use std::fs;
use std::os::unix::fs::PermissionsExt as _;
use std::time::{Duration, Instant};

use byte_stack_core::proc::{
    Call, EnvMap, Guard, Runner, find_program, gh, gh_failure, is_executable, time_limit,
};

use crate::common::{Temp, env};

const SECOND: Duration = Duration::from_secs(1);

fn sh(script: &str, timeout: Duration) -> Call {
    Call::new("sh", ["-c", script], env(), timeout)
}

fn program(folder: &Temp, name: &str, mode: u32) {
    let path = folder.write(name, "#!/bin/sh\necho ran\n");
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
}

#[test]
fn a_call_gives_the_code_and_both_streams() {
    let folder = Temp::new();
    let call = sh("cat; pwd; echo no >&2; exit 3", SECOND * 20)
        .stdin("in\n")
        .cwd(folder.path());
    let output = Runner::native().run(&call).unwrap();
    assert_eq!(
        output.stdout_text(),
        format!("in\n{}\n", folder.path().display())
    );
    assert_eq!(
        (output.code, output.stderr_text().as_str(), output.success()),
        (3, "no\n", false)
    );
}

#[test]
fn output_larger_than_a_pipe_does_not_block() {
    let input = "x".repeat(1_000_000);
    let call = sh("tee /dev/stderr", SECOND * 20).stdin(input.as_str());
    let output = Runner::native().run(&call).unwrap();
    assert_eq!(
        (output.stdout.len(), output.stderr.len()),
        (input.len(), input.len())
    );
    // A program that never reads its input is no failure.
    let call = sh("exit 0", SECOND * 20).stdin(input);
    assert!(Runner::native().run(&call).unwrap().success());
}

#[test]
fn a_time_limit_ends_the_whole_group() {
    let folder = Temp::new();
    for script in [
        "sleep 30",
        "sleep 30 & exit 0",
        "(sleep 2; touch late) & sleep 30",
    ] {
        let start = Instant::now();
        let error = Runner::native()
            .run(&sh(script, SECOND / 2).cwd(folder.path()))
            .unwrap_err();
        assert!(error.is_timeout(), "{script}: {error}");
        assert!(start.elapsed() < SECOND * 10, "{script}");
    }
    std::thread::sleep(SECOND * 5 / 2);
    assert_eq!(
        folder.names(""),
        Vec::<String>::new(),
        "a child outlived the limit"
    );
}

#[test]
fn a_guard_gives_programs_a_folder_and_removes_it() {
    let guard = Guard::start(&env()).unwrap();
    let folder = guard.folder().to_path_buf();
    let run = |script: &str, timeout| {
        let call = sh(script, timeout).cwd(&folder);
        Runner::native().run_guarded(&call, &guard)
    };
    let output = run("cat; pwd; echo no >&2; exit 3", SECOND * 20).unwrap();
    assert_eq!(
        (output.code, output.stdout_text(), output.stderr_text()),
        (3, format!("{}\n", folder.display()), "no\n".to_owned())
    );
    assert_eq!(run("kill -SEGV $$", SECOND * 20).unwrap().code, -11);
    assert!(run("sleep 30", SECOND / 2).unwrap_err().is_timeout());
    let missing = Call::new("no-such-program", [""; 0], env(), SECOND);
    let error = Runner::native().run_guarded(&missing, &guard).unwrap_err();
    assert!(error.is_missing(), "{error}");
    // A test can leave a folder that nobody can write to.
    run(
        "mkdir locked && touch locked/file && chmod 500 locked",
        SECOND * 20,
    )
    .unwrap();
    assert!(folder.join("locked/file").exists());
    drop(guard);
    assert!(!folder.exists());
}

#[test]
fn a_program_comes_from_absolute_folders_only() {
    let folder = Temp::new();
    program(&folder, "tool", 0o755);
    program(&folder, "data", 0o644);
    fs::create_dir(folder.path().join("dir")).unwrap();
    let path = folder.path().as_os_str();
    assert_eq!(find_program("tool", path), Some(folder.path().join("tool")));
    for name in ["data", "dir", "absent", "", "./tool", "../x/tool"] {
        assert_eq!(find_program(name, path), None, "{name:?}");
    }
    assert!(!is_executable(&folder.path().join("dir")));
    // An empty or relative part of PATH means the current folder.
    for relative in ["", ":", ".", "./", "::."] {
        let env = EnvMap::from([("PATH".into(), relative.into())]);
        let call = Call::new("tool", [""; 0], env, SECOND).cwd(folder.path());
        assert!(
            Runner::native().run(&call).unwrap_err().is_missing(),
            "{relative:?}"
        );
    }
    // A safe lookup does not see the caller's PATH.
    let env = EnvMap::from([("PATH".into(), path.into())]);
    let call = Call::new("tool", [""; 0], env, SECOND);
    assert!(Runner::native().run(&call).unwrap().success());
    assert!(
        Runner::native()
            .run(&call.safe_lookup())
            .unwrap_err()
            .is_missing()
    );
}

#[test]
fn a_time_setting_must_be_a_sane_number() {
    let limit = |value: &str| time_limit(&EnvMap::from([("T".into(), value.into())]), "T", SECOND);
    assert_eq!(limit(" 2.5 "), SECOND * 5 / 2);
    for bad in ["", "soon", "0", "-1", "nan", "inf", "1e300", "86401"] {
        assert_eq!(limit(bad), SECOND, "{bad}");
    }
}

#[test]
fn gh_errors_say_what_to_do_and_repeat_nothing() {
    for (code, stderr, expected) in [
        (4, "", "not signed in"),
        (
            1,
            "HTTP 401: Bad credentials SYNTHETICMARKERQX",
            "not signed in",
        ),
        (
            1,
            "GraphQL: Could not resolve to a Repository SYNTHETICMARKERQX",
            "did not find",
        ),
        (
            1,
            "API rate limit exceeded for SYNTHETICMARKERQX",
            "rate limit",
        ),
        (
            1,
            "dial tcp: lookup SYNTHETICMARKERQX: no such host",
            "could not reach",
        ),
        (7, "SYNTHETICMARKERQX", "exit code 7"),
    ] {
        let error = gh_failure(code, stderr);
        assert!(error.message().contains(expected), "{error}");
        assert!(!error.message().contains("SYNTHETICMARKERQX"), "{error}");
    }
    let (runner, calls) = Runner::new_mocked();
    calls.output(0, "{}", "");
    calls.timeout();
    calls.missing();
    let env = EnvMap::from([
        ("GIT_DIR".into(), "/x".into()),
        ("GH_TOKEN".into(), "t".into()),
    ]);
    let ask = || gh(&runner, &["pr", "view"], &env, SECOND);
    assert_eq!(ask().unwrap(), "{}");
    assert!(ask().unwrap_err().message().contains("in time"));
    assert!(ask().unwrap_err().message().contains("did not start"));
    let call = &calls.calls()[0];
    assert_eq!(
        (call.program(), call.args()),
        ("gh", &["pr".into(), "view".into()][..])
    );
    assert!(
        call.env().contains_key(OsStr::new("GH_TOKEN"))
            && !call.env().contains_key(OsStr::new("GIT_DIR"))
    );
}

#[test]
fn a_detached_program_outlives_the_call() {
    let folder = Temp::new();
    let start = Instant::now();
    Runner::native()
        .spawn_detached(&sh("sleep 1; echo x > done", SECOND).cwd(folder.path()))
        .unwrap();
    assert!(start.elapsed() < SECOND / 2);
    while !folder.path().join("done").exists() {
        assert!(start.elapsed() < SECOND * 20);
        std::thread::sleep(SECOND / 20);
    }
}
