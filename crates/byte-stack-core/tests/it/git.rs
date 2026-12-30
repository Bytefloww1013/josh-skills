//! Git calls in odd repositories, and in an environment that points elsewhere.

use std::ffi::OsStr;
use std::fs;
use std::path::{Path, PathBuf};

use byte_stack_core::git::{GIT_ENV_DROP, Git, clean_git_env, git_blob_sha1};
use byte_stack_core::proc::{EnvMap, Runner};

use crate::common::{Temp, env, git};

fn repo() -> Temp {
    let repo = Temp::new();
    repo.write("a file", "one\n");
    repo.write("docs/x.md", "x\n");
    repo.commit_all();
    repo
}

fn native() -> Git {
    Git::new(Runner::native(), &env())
}

#[test]
fn variables_of_an_outer_hook_do_not_redirect_git() {
    let (inner, outer) = (repo(), repo());
    let mut env = env();
    for name in GIT_ENV_DROP {
        env.insert(name.into(), outer.path().join(".git").into());
    }
    let clean = clean_git_env(&env);
    assert!(
        GIT_ENV_DROP
            .iter()
            .all(|name| !clean.contains_key(OsStr::new(name)))
    );
    let polluted = Git::new(Runner::native(), &env);
    assert_eq!(
        polluted.worktree_root(&inner.path().join("docs")).unwrap(),
        inner.path()
    );
    assert_eq!(
        polluted.head_sha(inner.path()).unwrap(),
        git(inner.path(), &["rev-parse", "HEAD"])
    );
}

#[test]
fn a_blob_has_the_id_that_git_gives_it() {
    let repo = repo();
    for content in ["", "one\n", "é\0"] {
        let path = repo.write("blob", content);
        assert_eq!(
            git_blob_sha1(content.as_bytes()),
            git(repo.path(), &["hash-object", path.to_str().unwrap()])
        );
    }
}

#[test]
fn a_folder_outside_git_is_told_from_a_failure() {
    let folder = Temp::new();
    assert_eq!(native().checkout(folder.path()).unwrap(), None);
    assert!(
        native()
            .worktree_root(folder.path())
            .unwrap_err()
            .is_not_a_repo()
    );
    let root = native().project_root(folder.path());
    assert_eq!((root.root.as_path(), root.is_git), (folder.path(), false));
    let (runner, calls) = Runner::new_mocked();
    calls.timeout();
    let error = Git::new(runner, &EnvMap::new())
        .checkout(folder.path())
        .unwrap_err();
    assert!(error.is_timeout(), "a slow Git is no missing repository");
}

#[test]
fn a_linked_worktree_is_its_own_root() {
    let repo = repo();
    let linked = Temp::new();
    let tree = linked.path().join("tree");
    git(
        repo.path(),
        &["worktree", "add", "-q", tree.to_str().unwrap()],
    );
    assert_eq!(native().worktree_root(&tree.join("docs")).unwrap(), tree);
}

#[test]
fn status_keeps_odd_names_whole() {
    let repo = repo();
    git(repo.path(), &["mv", "a file", "new\nname"]);
    repo.write("docs/x.md", "changed\n");
    repo.write(" lead -> tail", "");
    let entries = native()
        .status_porcelain_z(repo.path(), None, true)
        .unwrap();
    let mut seen: Vec<(String, PathBuf, Option<PathBuf>)> = entries
        .into_iter()
        .map(|entry| {
            (
                String::from_utf8_lossy(&entry.code).into_owned(),
                entry.path,
                entry.source,
            )
        })
        .collect();
    seen.sort();
    assert_eq!(
        seen,
        [
            (" M".to_owned(), "docs/x.md".into(), None),
            ("??".to_owned(), " lead -> tail".into(), None),
            ("R ".to_owned(), "new\nname".into(), Some("a file".into())),
        ]
    );
}

#[test]
fn listed_files_keep_odd_names_whole() {
    let repo = repo();
    repo.write("tab\tnew\nline", "x");
    git(repo.path(), &["add", "-A"]);
    let files = native().ls_files_z(repo.path()).unwrap();
    assert_eq!(
        files,
        [
            Path::new("a file"),
            Path::new("docs/x.md"),
            Path::new("tab\tnew\nline")
        ]
    );
    let staged = native().ls_files_s_z(repo.path()).unwrap();
    assert_eq!(
        staged
            .iter()
            .map(|(_, path)| path.clone())
            .collect::<Vec<_>>(),
        files
    );
}

#[test]
fn an_unfinished_merge_shows() {
    let repo = repo();
    assert!(!native().operation_in_progress(repo.path()).unwrap());
    fs::write(repo.path().join(".git/MERGE_HEAD"), "x").unwrap();
    assert!(native().operation_in_progress(repo.path()).unwrap());
}

#[test]
fn ignored_files_and_commit_times() {
    let repo = repo();
    repo.write(".gitignore", "*.log\n");
    assert!(
        native()
            .check_ignore(repo.path(), Path::new("a.log"))
            .unwrap()
    );
    assert!(
        !native()
            .check_ignore(repo.path(), Path::new("a file"))
            .unwrap()
    );
    let time = git(repo.path(), &["log", "-1", "--format=%ct"])
        .parse()
        .unwrap();
    assert_eq!(
        native()
            .log_last_commit_time(repo.path(), Path::new("a file"))
            .unwrap(),
        Some(time)
    );
    assert_eq!(
        native()
            .log_last_commit_time(repo.path(), Path::new("absent"))
            .unwrap(),
        None
    );
}

#[test]
fn a_name_that_looks_like_a_flag_is_refused() {
    let repo = repo();
    native().show(repo.path(), "--output=made").unwrap_err();
    native()
        .fetch(repo.path(), "--upload-pack=touch made", "main")
        .unwrap_err();
    native()
        .fetch(repo.path(), "origin", "--force")
        .unwrap_err();
    assert!(!repo.path().join("made").exists());
    assert_eq!(native().show(repo.path(), "HEAD:a file").unwrap(), "one\n");
}

#[test]
fn restore_changes_one_folder_only() {
    let repo = repo();
    repo.write("a file", "mine\n");
    repo.write("docs/x.md", "changed\n");
    repo.write("docs/new.md", "new\n");
    repo.write("docs-2/keep.md", "keep\n");
    for scope in ["", "/", "..", "docs/../..", "/tmp", "."] {
        native()
            .restore_paths(repo.path(), Path::new(scope))
            .unwrap_err();
    }
    native()
        .restore_paths(repo.path(), Path::new("docs"))
        .unwrap();
    assert_eq!(repo.names("docs"), ["x.md"]);
    assert_eq!(
        fs::read_to_string(repo.path().join("docs/x.md")).unwrap(),
        "x\n"
    );
    assert_eq!(
        fs::read_to_string(repo.path().join("a file")).unwrap(),
        "mine\n"
    );
    assert_eq!(repo.names("docs-2"), ["keep.md"]);
}

#[test]
fn an_error_repeats_nothing_that_git_printed() {
    let repo = repo();
    let error = native()
        .rev_parse(repo.path(), &["--verify", "SYNTHETICMARKERQX"])
        .unwrap_err();
    assert!(!format!("{error} {}", error.fixed()).contains("SYNTHETICMARKERQX"));
    assert!(error.exit_code().is_some_and(|code| code != 0));
}

#[test]
fn a_branch_is_docs_only_when_each_changed_file_is() {
    let (repo, outer) = (repo(), repo());
    let at = repo.path();
    // An outer hook's variables point at another repository.
    let mut polluted = env();
    for name in GIT_ENV_DROP {
        polluted.insert(name.into(), outer.path().join(".git").into());
    }
    let native = Git::new(Runner::native(), &polluted);
    native.default_branch(at).unwrap_err();
    native.is_docs_only(at, None).unwrap_err();

    git(at, &["checkout", "-q", "-b", "topic"]);
    assert!(!native.is_docs_only(at, Some("main")).unwrap());
    repo.write("docs/new\nline.MD", "x\n");
    git(at, &["add", "-A"]);
    git(at, &["commit", "-q", "-m", "docs"]);
    assert_eq!(
        native.changed_files(at, "main").unwrap(),
        [PathBuf::from("docs/new\nline.MD")]
    );
    assert!(native.is_docs_only(at, Some("main")).unwrap());

    git(at, &["update-ref", "refs/remotes/origin/main", "main"]);
    let head = "refs/remotes/origin/HEAD";
    git(at, &["symbolic-ref", head, "refs/remotes/origin/main"]);
    assert_eq!(native.default_branch(at).unwrap(), "main");
    assert!(native.is_docs_only(at, None).unwrap());

    // A rename from code to a document still removes code.
    git(at, &["mv", "a file", "a.md"]);
    git(at, &["commit", "-q", "-m", "rename"]);
    assert!(!native.is_docs_only(at, Some("main")).unwrap());
    for base in ["", "--output=x", "no-such-branch"] {
        assert!(native.changed_files(at, base).is_err(), "{base}");
    }
}
