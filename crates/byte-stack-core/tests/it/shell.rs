//! What the shell reader sees in Bash commands.

use std::path::{Path, PathBuf};

use byte_stack_core::shell::{
    Arg, ArgKind, Input, MAX_GH_READINGS, ShellAnalysis, ShellContext, ShellIssue, SimpleCommand,
    check_argv, gh_readings, mutated_paths, parse_gh_api, parse_gh_post, parse_simple_commands,
    pipelines, sed_written_text, tokenize,
};

use crate::cpu::CpuClock;

fn read(cmd: &str) -> ShellAnalysis {
    let context = ShellContext {
        cwd: Some(PathBuf::from("/work")),
        home: Some(PathBuf::from("/users/me")),
    };
    parse_simple_commands(cmd, &context).unwrap_or_else(|error| panic!("{cmd}: {error}"))
}

/// The commands as text, with `?` before a word whose value is unknown and `@` before a file's content.
fn commands(cmd: &str) -> Vec<String> {
    let word = |arg: &Arg| match &arg.kind {
        ArgKind::Literal => arg.text.clone(),
        ArgKind::File(path) => format!("@{path}"),
        ArgKind::Computed => format!("?{}", arg.text),
    };
    read(cmd)
        .commands
        .iter()
        .map(|command| command.argv.iter().map(word).collect::<Vec<_>>().join("|"))
        .collect()
}

fn writes(cmd: &str) -> Vec<String> {
    mutated_paths(&read(cmd))
        .iter()
        .map(|path| path.display().to_string())
        .collect()
}

#[test]
fn quotes_decide_what_the_program_gets() {
    for (cmd, expected) in [
        ("echo 'Mention $PATH'", "echo|Mention $PATH"),
        (r#"echo "a \$b \"c\" \d""#, r#"echo|a $b "c" \d"#),
        (r"echo $'it\'s\tnew'", "echo|it's\tnew"),
        (r"echo a\ b '' c", "echo|a b||c"),
        ("echo a'b'\"c\"d", "echo|abcd"),
        ("echo $HOME/x \"$OTHER\"", "echo|/users/me/x|?$OTHER"),
        ("echo ~/x '~/x'", "echo|/users/me/x|~/x"),
        ("echo *.md '*.md'", "echo|?*.md|*.md"),
        ("echo a # gh pr comment 1", "echo|a"),
        ("echo a#b", "echo|a#b"),
        ("echo a\\\nb", "echo|ab"),
    ] {
        assert_eq!(commands(cmd), [expected], "{cmd}");
    }
}

#[test]
fn wrappers_come_off() {
    for cmd in [
        "rm x",
        "env -u A -C /tmp B=1 rm x",
        "sudo -u root rm x",
        "timeout -k 5 10s rm x",
        "timeout --signal=KILL 10 rm x",
        "nohup nice -n 5 rm x",
        "command rm x",
        "exec rm x",
        "time -p rm x",
        "rtk rm x",
        "rtk proxy rm x",
        "stdbuf -oL rm x",
        "A=1 B=2 rm x",
        "! rm x",
        "/usr/bin/env rm x",
    ] {
        assert_eq!(commands(cmd), ["rm|x"], "{cmd}");
    }
    // These wrappers run nothing here.
    assert_eq!(commands("command -v rm"), ["command|-v|rm"]);
    assert_eq!(commands("env"), ["env"]);
    // A quoted text or a search for the command is not the command.
    assert_eq!(commands("rg 'rm x' docs"), ["rg|rm x|docs"]);
}

#[test]
fn every_block_form_is_read() {
    for cmd in [
        "{ rm x; }",
        "( rm x )",
        "((rm x))\n",
        "(rm x) && :",
        "if rm x; then :; fi",
        "if :; then rm x; fi",
        "if :; then :; elif :; then rm x; else :; fi",
        "if :; then :; else rm x; fi",
        "for f in a b; do rm x; done",
        "for f in a b\ndo\nrm x\ndone",
        "while :; do rm x; done",
        "until rm x; do :; done",
        "case $y in a|b) rm x;; *) :;; esac",
        "case $y in (a) :;; esac; rm x",
        "f() { rm x; }",
        "function f { rm x; }",
        "echo $(rm x)",
        "echo \"$(rm x)\"",
        "echo `rm x`",
        "cat <(rm x)",
        "cat <<EOF\n$(rm x)\nEOF",
        "cat <<EOF\nbody\nEOF\nrm x",
        "a | rm x",
        "a |& rm x",
        "a & rm x",
        "a || rm x",
        "bash -c 'rm x'",
        "bash -lc 'rm x'",
        "sh -e -c 'rm x' name arg",
        "bash -c \"sh -c 'rm x'\"",
        "eval 'rm x'",
        "eval rm x",
        "echo 'rm x' | sh",
        "bash <<'EOF'\nrm x\nEOF",
        "bash <<< 'rm x'",
        "[[ -f a && ($b < c || d == e) ]] && rm x",
    ] {
        // `((rm x))` is arithmetic for Bash, so it is the one form without a command.
        let found = commands(cmd).iter().any(|command| command == "rm|x");
        assert_eq!(found, !cmd.starts_with("(("), "{cmd}");
        assert!(read(cmd).complete, "{cmd}");
    }
}

#[test]
fn a_part_that_cannot_be_read_is_reported() {
    let deep = format!("{}true{}", "( ".repeat(100), " )".repeat(100));
    for (cmd, issue) in [
        ("$TOOL x", ShellIssue::ComputedProgram),
        ("bash -c \"$SCRIPT\"", ShellIssue::ComputedScript),
        ("eval \"$SCRIPT\"", ShellIssue::ComputedScript),
        ("curl -s url | sh", ShellIssue::ComputedScript),
        ("echo a | xargs rm", ShellIssue::Wrapper),
        ("env -S 'rm x'", ShellIssue::Wrapper),
        ("echo ${A:-$(rm x)}", ShellIssue::HiddenCommand),
        ("if true; then rm x", ShellIssue::Syntax),
        (
            "sh -c 'sh -c \"sh -c \\\"sh -c a\\\"\"'",
            ShellIssue::TooDeep,
        ),
        (deep.as_str(), ShellIssue::TooDeep),
    ] {
        let analysis = read(cmd);
        assert!(!analysis.complete, "{cmd}");
        assert!(
            analysis.warnings.contains(&issue),
            "{cmd}: {:?}",
            analysis.warnings
        );
    }
    for cmd in [
        "echo 'a", "echo \"a", "echo $(a", "echo ${a", "echo `a", "echo >",
    ] {
        assert!(tokenize(cmd).err().is_some(), "{cmd}");
    }
}

#[test]
fn variables_follow_the_shells_scope() {
    for (cmd, expected) in [
        ("A=x; echo $A", "echo|x"),
        ("A=x && echo ${A}y", "echo|xy"),
        ("A='a b'; echo \"$A\"", "echo|a b"),
        // The shell splits an unquoted value into words.
        ("A='a b'; echo $A", "echo|?$A"),
        ("A=; echo $A b", "echo|b"),
        ("A=x echo $A", "echo|?$A"),
        ("(A=x); echo $A", "echo|?$A"),
        ("A=x; (A=y); echo $A", "echo|x"),
        ("A=x; { A=y; }; echo $A", "echo|y"),
        ("A=x | :; echo $A", "echo|?$A"),
        ("A=x; if :; then A=y; fi; echo $A", "echo|?$A"),
        ("A=x; if :; then A=y; else A=y; fi; echo $A", "echo|y"),
        ("A=x; for i in 1 2; do echo $A; A=y; done", "echo|?$A"),
        ("A=x; false || A=y; echo $A", "echo|?$A"),
        ("A=x; read A; echo $A", "echo|?$A"),
        ("f() { A=y; }; A=x; f; echo $A", "echo|?$A"),
        ("A=1; ((A += 1)); echo $A", "echo|?$A"),
        // The third round prints `y`.
        (
            "A=x; B=x; for i in 1 2 3; do echo $A; A=$B; B=y; done",
            "echo|?$A",
        ),
        ("A=x; unset A; echo $A", "echo|?$A"),
        ("A=x; A+=y; echo $A", "echo|?$A"),
        ("A=x; printf -v A y; echo $A", "echo|?$A"),
        ("A=x; . ./other; echo $A", "echo|?$A"),
        ("export A=x; bash -c 'echo $A'", "echo|x"),
        ("A=x; bash -c 'echo $A'", "echo|?$A"),
        ("A=x bash -c 'echo $A'", "echo|x"),
        ("for f in only; do echo $f; done", "echo|only"),
        ("for f in a b; do echo $f; done", "echo|?$f"),
        ("A=$(cat <<'E'\nbody\nE\n); echo \"$A\"", "echo|body"),
    ] {
        let last = commands(cmd)
            .into_iter()
            .rfind(|command| command.starts_with("echo"));
        assert_eq!(last.as_deref(), Some(expected), "{cmd}");
    }
}

#[test]
fn the_folder_follows_cd() {
    for (cmd, expected) in [
        ("rm x", Some("/work")),
        ("cd sub && rm x", Some("/work/sub")),
        ("cd /other; rm x", Some("/other")),
        ("cd ..; rm x", Some("/")),
        ("cd; rm x", Some("/users/me")),
        ("(cd /other); rm x", Some("/work")),
        ("cd /other | :; rm x", Some("/work")),
        ("env -C /other rm x", Some("/other")),
        ("cd /other || exit 1; rm x", Some("/other")),
        ("cd /other || { echo no; exit 1; }; rm x", Some("/other")),
        ("f() { cd /other; }; rm x", Some("/work")),
        ("f() { cd /other; }; f; rm x", None),
        ("while :; do cd sub; done; rm x", None),
        ("cd -; rm x", None),
        ("cd \"$DIR\"; rm x", None),
        ("pushd /other; rm x", None),
        ("if :; then cd /other; fi; rm x", None),
        ("cd /other || true; rm x", None),
    ] {
        let analysis = read(cmd);
        let last = analysis.commands.last().expect("a command");
        assert_eq!(last.name(), Some("rm"), "{cmd}");
        assert_eq!(last.cwd.as_deref(), expected.map(Path::new), "{cmd}");
    }
}

#[test]
fn a_body_from_a_file_or_a_heredoc_is_told_apart() {
    assert_eq!(
        commands("gh pr comment 1 -b \"$(cat body.md)\""),
        ["cat|body.md", "gh|pr|comment|1|-b|@body.md"]
    );
    assert_eq!(
        commands("gh pr comment 1 -b \"$(<body.md)\""),
        ["gh|pr|comment|1|-b|@body.md"]
    );
    assert_eq!(
        commands("gh pr comment 1 -b \"$(cat <<'EOF'\ncosts $5 `x`\n\nEOF\n)\"").last(),
        Some(&"gh|pr|comment|1|-b|costs $5 `x`".to_owned())
    );
    let expanded = commands("gh pr comment 1 -b \"$(cat <<EOF\nby $USER\nEOF\n)\"");
    assert!(expanded.last().is_some_and(|text| text.contains("|?")));
    let input = &read("gh pr comment 1 -F - <<'EOF'\nbody\nEOF").commands[0].input;
    assert_eq!(*input, Input::Text("body".to_owned()));
}

#[test]
fn writes_name_their_files() {
    for (cmd, expected) in [
        ("echo a > x", &["/work/x"][..]),
        ("echo a >> sub/x 2>err", &["/work/sub/x", "/work/err"]),
        ("echo a &> x", &["/work/x"]),
        ("echo a >| x", &["/work/x"]),
        ("> x", &["/work/x"]),
        ("echo a > /dev/null 2>&1", &[]),
        ("cat < x", &[]),
        ("{ echo a; } > x", &["/work/x"]),
        ("cd sub; echo a > x", &["/work/sub/x"]),
        ("echo a | tee -a x y", &["/work/x", "/work/y"]),
        ("sed -i 's/a/b/' x y", &["/work/x", "/work/y"]),
        ("sed -i -e s/a/b/ x", &["/work/x"]),
        ("sed --in-place=.bak s/a/b/ x", &["/work/x"]),
        ("sed -i -e s/a/b/ -- -f", &["/work/-f"]),
        ("sed s/a/b/ x", &[]),
        ("rm -rf x", &["/work/x"]),
        ("truncate -s 0 x", &["/work/x"]),
        ("dd if=a of=x", &["/work/x"]),
        ("touch x", &["/work/x"]),
        ("mv a x", &["/work/x", "/work/x/a", "/work/a"]),
        ("cp -t out a", &["/work/out", "/work/out/a"]),
        (
            "python3 -c 'open(\"x.md\", \"w\").write(\"\")'",
            &["/work/x.md"],
        ),
        (
            "python3 - <<'E'\nPath('x.md').write_text('')\nE",
            &["/work/x.md"],
        ),
        ("python3 -c 'print(\"x.md\")'", &[]),
        ("sudo tee /etc/x", &["/etc/x"]),
        ("bash -c 'echo a > x'", &["/work/x"]),
        // The shell opens the file of a block that runs nothing.
        ("case a in b) ;; esac > x", &["/work/x"]),
        ("case a in b) ;; esac 2>> x", &["/work/x"]),
        ("cd sub; case a in b) ;; esac > x", &["/work/sub/x"]),
        ("(case a in b) ;; esac) > x", &["/work/x"]),
        (
            "for i in 1; do case a in b) ;; esac; done > x",
            &["/work/x"],
        ),
        (
            "if :; then :; else case a in b) ;; esac; fi > x",
            &["/work/x"],
        ),
        ("((n += 1)) > x", &["/work/x"]),
        ("case a in b) ;; esac < x", &[]),
        ("case a in b) ;; esac > /dev/null", &[]),
        ("echo '> x'", &[]),
    ] {
        assert_eq!(writes(cmd), expected, "{cmd}");
    }
    let unknown = &read("echo a > \"$FILE\"").commands[0].writes;
    assert_eq!(unknown.len(), 1);
    assert_eq!(unknown[0].path, None);
}

#[test]
fn redirections_after_fi_hold_for_every_branch() {
    let analysis = read("if a; then b; elif c; then d; else e; fi > x");
    for command in &analysis.commands {
        let paths: Vec<_> = command.writes.iter().map(|write| &write.path).collect();
        assert_eq!(
            paths,
            [&Some(PathBuf::from("/work/x"))],
            "{:?}",
            command.name()
        );
    }
    assert_eq!(analysis.commands.len(), 5);
    assert!(analysis.complete);
    // A block without output files adds no command.
    assert_eq!(read("case a in b) ;; esac < x").commands, []);
}

#[test]
fn pipelines_keep_the_stages() {
    let groups = pipelines(&tokenize("A=1 cat <<'E' | tee log > out; ls\nx\nE\n").expect("valid"));
    assert_eq!(groups.len(), 2);
    let [cat, tee] = groups[0].as_slice() else {
        panic!("two stages")
    };
    assert_eq!(
        (cat.stdin.as_slice(), cat.literal, cat.piped),
        (&["x".to_owned()][..], true, false)
    );
    assert_eq!(
        cat.words
            .iter()
            .map(byte_stack_core::shell::Word::text)
            .collect::<Vec<_>>(),
        ["A=1", "cat"]
    );
    assert_eq!(tee.outs[0].text(), "out");
    assert!(tee.piped);
}

fn args<'a>(words: impl IntoIterator<Item = &'a str>) -> Vec<Arg> {
    words.into_iter().map(Arg::literal).collect()
}

#[test]
fn sed_text_is_read_or_unknown() {
    for (words, expected) in [
        (&["-i", "s/a/b/g", "x"][..], Some(&["b"][..])),
        (
            &["-i", "-e", "s/a/b/", "-e", "s|c|d/e|", "x"],
            Some(&["b", "d/e"]),
        ),
        (&["-i", "--expression=s#a#\\##", "x"], Some(&["\\#"])),
        (&["-i", "3a\\new line", "x"], Some(&["new line"])),
        (&["-i", "/a/,$c text", "x"], Some(&[" text"])),
        (&["-i", "/a/d", "x"], None),
        (&["-i", "s/a/b/;s/c/d/", "x"], None),
        (&["-i", "-f", "script", "x"], None),
        (&["-i", "s/a/b", "x"], None),
    ] {
        let expected = expected.map(|texts| {
            texts
                .iter()
                .map(|&text| text.to_owned())
                .collect::<Vec<_>>()
        });
        assert_eq!(
            sed_written_text(&args(words.iter().copied())),
            expected,
            "{words:?}"
        );
    }
}

#[test]
#[expect(clippy::too_many_lines, reason = "one table of commands")]
fn gh_posts_are_found_with_their_text() {
    let text = |arg: &Option<Arg>| arg.as_ref().map(|arg| arg.text.clone());
    for (cmd, command, title, body, file, posts) in [
        (
            "pr create -t T -b B",
            "pr create",
            Some("T"),
            Some("B"),
            None,
            true,
        ),
        (
            "pr new --title=T --body-file=f",
            "pr create",
            Some("T"),
            None,
            Some("f"),
            true,
        ),
        (
            "-R o/r issue comment 5 -bB",
            "issue comment",
            None,
            Some("B"),
            None,
            true,
        ),
        (
            "issue new -F f",
            "issue create",
            None,
            None,
            Some("f"),
            true,
        ),
        (
            "pr review 1 -ab B",
            "pr review",
            None,
            Some("B"),
            None,
            true,
        ),
        (
            "pr create -dt T --dry-run",
            "pr create",
            Some("T"),
            None,
            None,
            false,
        ),
        (
            "pr create --dry-run --dry-run=false",
            "pr create",
            None,
            None,
            None,
            true,
        ),
        // gh reads this `--dry-run` as the label.
        (
            "pr create -l --dry-run -b B",
            "pr create",
            None,
            Some("B"),
            None,
            true,
        ),
        (
            "pr create -dl --dry-run -b B",
            "pr create",
            None,
            Some("B"),
            None,
            true,
        ),
        (
            "pr create -dlbug -b B --dry-run",
            "pr create",
            None,
            Some("B"),
            None,
            false,
        ),
        (
            "pr create -dz --dry-run",
            "pr create",
            None,
            None,
            None,
            true,
        ),
        (
            "pr comment 1 --dry-run -b B",
            "pr comment",
            None,
            Some("B"),
            None,
            true,
        ),
    ] {
        let post = parse_gh_post(&args(cmd.split(' '))).unwrap_or_else(|| panic!("{cmd}"));
        assert_eq!(post.command, command, "{cmd}");
        assert_eq!(text(&post.title).as_deref(), title, "{cmd}");
        assert_eq!(text(&post.body).as_deref(), body, "{cmd}");
        assert_eq!(text(&post.body_file).as_deref(), file, "{cmd}");
        assert_eq!(post.posts(), posts, "{cmd}");
    }
    for cmd in ["pr view 1", "issue list", "pr", "repo create x", "api x"] {
        assert_eq!(parse_gh_post(&args(cmd.split(' '))), None, "{cmd}");
    }
    let flags = read("gh pr create --dry-run $FLAGS").commands[0].clone();
    assert!(parse_gh_post(flags.args()).is_some_and(|post| post.unsure && post.posts()));
}

#[test]
fn a_gh_call_for_help_posts_nothing() {
    let posts = |cmd: &str| {
        let analysis = read(cmd);
        let args = analysis.commands[0].args();
        parse_gh_post(args).map_or_else(
            || parse_gh_api(args).is_some_and(|call| call.creates_pull_request()),
            |post| post.posts(),
        )
    };
    for cmd in [
        "gh pr create --help",
        "gh pr create -h",
        "gh --help pr create",
        "gh -h pr create",
        "gh pr --help create",
        "gh pr -h create",
        "gh --help=true pr create",
        "gh pr new --help",
        "gh pr new -dh",
        "gh pr create --dry-run -h",
        "gh pr create --title t --help=true",
        "gh issue comment 1 -h",
        "gh api repos/o/r/pulls -f title=t --help",
        "gh api -X POST repos/o/r/pulls -h",
        "gh --help api repos/o/r/pulls -f title=t",
        "gh -h api -X POST repos/o/r/pulls",
    ] {
        assert!(!posts(cmd), "{cmd}");
    }
    for cmd in [
        "gh pr create --title --help",
        "gh pr create --body -h",
        "gh pr create -th",
        "gh pr create --head --help",
        "gh pr create -z --help",
        "gh pr create -- --help",
        "gh pr create $FLAGS --help",
        "gh pr create --help=false",
        "gh pr create --help --help=false",
        "gh --help=false pr create",
        "gh --help pr create --help=false",
        "gh -z --help pr create",
        "gh -h=false pr create",
        "gh --help pr create $FLAGS",
        "gh --$X --help pr create",
        "gh --repo $R --help pr create",
        "gh pr create -h=false",
        "gh pr comment 1 -h=false -b B",
        "gh api repos/o/r/pulls -f --help",
        "gh api repos/o/r/pulls -f title=t -- --help",
        "gh api repos/o/r/pulls -f title=t --help=false",
        "gh api repos/o/r/pulls -f title=t -h=false",
        "gh api repos/o/r/pulls -f title=t $FLAGS -h",
        "gh --help=false api repos/o/r/pulls -f title=t",
        "gh --help api repos/o/r/pulls -f title=t --help=false",
        "gh -z --help api repos/o/r/pulls -f title=t",
        "gh --$X --help api repos/o/r/pulls -f title=t",
        "gh --help api repos/o/r/pulls -f title=t $FLAGS",
    ] {
        assert!(posts(cmd), "{cmd}");
    }
}

#[test]
fn a_gh_post_names_its_repository_and_branch() {
    for cmd in [
        "pr create --repo o/r --head b",
        "pr create -R=o/r -Hb",
        "pr create --repo=o/r -dH b",
        "pr -R o/r create --head=b",
        "pr -Ro/r new -H b",
        "pr --repo=o/r create -H=b",
    ] {
        let post = parse_gh_post(&args(cmd.split(' '))).unwrap_or_else(|| panic!("{cmd}"));
        assert_eq!(
            post.repo.as_ref().and_then(Arg::known),
            Some("o/r"),
            "{cmd}"
        );
        assert_eq!(post.head.as_ref().and_then(Arg::known), Some("b"), "{cmd}");
        assert!(post.posts() && !post.unsure, "{cmd}");
    }
}

#[test]
fn gh_api_writes_are_found() {
    for (cmd, write) in [
        ("api user", false),
        ("api repos/o/r/issues --paginate -q .[].id", false),
        ("api repos/o/r/issues -X GET -f state=open", false),
        ("api -H Accept:x repos/o/r/issues", false),
        ("api graphql -f query={viewer{login}}", false),
        ("api repos/o/r/issues -f title=x", true),
        ("api repos/o/r/issues -Ftitle=x", true),
        ("api repos/o/r/issues --field=title=x", true),
        ("api repos/o/r/issues --input body.json", true),
        ("api -X DELETE repos/o/r/issues/1", true),
        ("api -XPATCH repos/o/r/issues/1", true),
        ("api --method=put repos/o/r/issues/1", true),
        ("api graphql -f query=mutation{x}", true),
        ("api /graphql -F query=@file", true),
        ("api graphql --input file", true),
        ("api", true),
    ] {
        let call = parse_gh_api(&args(cmd.split(' '))).unwrap_or_else(|| panic!("{cmd}"));
        assert_eq!(call.is_write(), write, "{cmd}");
    }
    let computed = read("gh api -X \"$METHOD\" user").commands[0].clone();
    assert!(parse_gh_api(computed.args()).is_some_and(|call| call.is_write()));
    for cmd in ["gh -XGET api user", "gh -X GET api user"] {
        let leading = read(cmd).commands[0].clone();
        assert!(
            parse_gh_api(leading.args()).is_some_and(|call| !call.unsure && !call.is_write()),
            "{cmd}"
        );
    }
    for cmd in [
        "gh -XPOST api repos/o/r/issues/1/comments",
        "gh -X POST api repos/o/r/issues/1/comments",
        "gh -fbody=hi api repos/o/r/issues/1/comments",
        "gh -f body=hi api repos/o/r/issues/1/comments",
        "gh --field=body=hi api repos/o/r/issues/1/comments",
        "gh -Fbody=@f api repos/o/r/issues/1/comments",
        "gh --input=f api repos/o/r/issues/1/comments",
        "gh --input f api repos/o/r/issues/1/comments",
        "gh -z api user",
        "gh --$X --help api user",
    ] {
        let leading = read(cmd).commands[0].clone();
        assert!(
            parse_gh_api(leading.args()).is_some_and(|call| call.is_write()),
            "{cmd}"
        );
    }
    for cmd in [
        "gh -ftitle=t api repos/o/r/pulls",
        "gh -f title=t api repos/o/r/pulls",
        "gh -XPOST api repos/o/r/pulls",
        "gh -X POST api repos/o/r/pulls",
    ] {
        let leading = read(cmd).commands[0].clone();
        assert!(
            parse_gh_api(leading.args()).is_some_and(|call| call.creates_pull_request()),
            "{cmd}"
        );
    }
    assert_eq!(parse_gh_api(&args(["pr", "view", "api"])), None);
}

#[test]
fn gh_api_shows_write_reads_method_fields_and_input() {
    for (cmd, expected) in [
        ("gh api user", false),
        ("gh api repos/o/$REPO/rulesets", false),
        ("gh api -H $HDR user", false),
        ("gh api repos/o/r/issues -f title=x", true),
        // A field named `query` makes a read only on the `graphql` endpoint.
        (
            "gh api repos/o/r/issues/3/comments -f query=x -f body=y",
            true,
        ),
        ("gh api /graphql -f query='{ viewer { login } }'", false),
        (
            "gh api 'graphql?x=1' -f query='{ viewer { login } }'",
            false,
        ),
        ("gh api repos/o/r/issues --input body.json", true),
        ("gh api repos/o/r/issues --input $FILE", true),
        ("gh api -X get search/issues -f q=$Q", false),
        (
            "gh api --method=get repos/o/r/issues --input body.json",
            false,
        ),
        ("gh api -X HEAD user", false),
        ("gh api -X HEAD repos/o/r/issues -f a=b", false),
        ("gh api -X POST repos/o/r/issues", true),
        ("gh api -X \"$METHOD\" user", true),
        ("gh api -X $METHOD repos/o/r/issues/3/comments", true),
        (
            "gh api graphql -f query='query($id: ID!) { node(id: $id) { id } }' -f id=$ID",
            false,
        ),
        (
            "gh api graphql -X POST -f query='{ viewer { login } }'",
            false,
        ),
        ("gh api graphql -H $HDR", false),
        ("gh api graphql -f id=$ID", true),
        ("gh api graphql -f query=@q.graphql", true),
        ("gh api graphql -f query=\"$QUERY\"", true),
        (
            "gh api graphql -f query='{ viewer { login } }' -f $FIELD",
            true,
        ),
        (
            "gh api graphql -f query='{ viewer { login } }' --input q.json",
            true,
        ),
        (
            "gh api graphql -f query='mutation { addStar(input: {}) { id } }'",
            true,
        ),
    ] {
        let call = parse_gh_api(read(cmd).commands[0].args()).unwrap_or_else(|| panic!("{cmd}"));
        assert_eq!(call.shows_write(), expected, "{cmd}");
    }
}

#[test]
fn a_check_is_one_allowed_command() {
    for command in [
        "git grep -qF 'a | b' -- src",
        "git merge-base --is-ancestor main HEAD",
        "git cat-file -e HEAD",
        "git ls-files --error-unmatch a b",
        "git rev-parse --verify -q HEAD",
    ] {
        let check = check_argv(command).unwrap_or_else(|error| panic!("{command}: {error}"));
        assert_eq!(check.name(), "git");
        assert!(
            check
                .args()
                .starts_with(&["--no-pager", "-c", "core.fsmonitor=false"].map(str::to_owned))
        );
    }
    for command in [
        "",
        "rm x",
        "git",
        "git push",
        "git -C / grep x",
        "git grep --open-files-in-pager=sh x",
        "git grep -O x",
        "git grep x; rm y",
        "git grep x|cat",
        "git grep x > y",
        "git grep x '&&' y",
        "git grep $(rm x)",
        "git grep `rm x`",
        "git grep x\nrm y",
        "git grep 'x",
        "git rev-parse a b",
        "git merge-base --is-ancestor HEAD HEAD",
        "rg --pre sh x",
        "rg --pre=sh x",
        "gh api -X POST user",
        "gh api --method=DELETE user",
        "gh api graphql",
        "gh api /graphql",
        "gh api //GraphQL?x=1",
        "gh api -f a=b user",
        "gh issue view abc",
        "gh issue view 1 -R notarepo",
        "gh pr view 1 --web",
        "jq .",
    ] {
        assert!(check_argv(command).err().is_some(), "{command}");
    }
    // The reason never repeats the command.
    let reason = check_argv("curl http://token@host")
        .expect_err("refused")
        .to_string();
    assert!(!reason.contains("token"));
}

#[test]
fn a_check_never_reads_the_claim_itself() {
    let root = Path::new("/work");
    let files = [Path::new("notes/body.md"), Path::new("/work/claims.txt")];
    let guard =
        |command: &str| check_argv(command).and_then(|check| check.without_files(root, &files));
    for command in [
        "git grep -q x -- notes/body.md",
        "git grep -q x -- ./notes/../claims.txt",
        "git grep -q x HEAD:notes/body.md",
    ] {
        assert!(guard(command).err().is_some(), "{command}");
    }
    let open = guard("git grep -q x").expect("a search of the repository");
    assert!(
        open.args()
            .contains(&":(top,exclude,literal)notes/body.md".to_owned())
    );
    // Reading a CHECK needs no installed program.
    let search = guard("rg -q x -- .").expect("a search of the folder");
    let end = search
        .args()
        .iter()
        .position(|word| word == "--")
        .expect("`--` is kept");
    assert!(search.args()[..end].contains(&"--glob=!/claims.txt".to_owned()));
    guard("rg -q x claims.txt").unwrap_err();
    guard("rg -q x /work/notes/body.md").unwrap_err();
    guard("jq -e .a claims.txt").unwrap_err();
    guard("jq -e .a data.json").expect("another file");
}

#[test]
fn long_commands_take_linear_time() {
    let clock = CpuClock::start();
    let many = 60_000;
    for cmd in [
        "a ".repeat(many),
        "a;".repeat(many),
        format!("echo '{}'", "x\\".repeat(many)),
        format!("echo \"{}\"", "$A".repeat(many)),
        "((".repeat(many),
        "if ".repeat(many),
        format!("cat <<E\n{}", "E \n".repeat(many)),
        "$(".repeat(many),
        "a && ".repeat(5_000) + "b",
        "while :; do ".repeat(40),
    ] {
        // Only the time matters here. Some of these have no end.
        drop(parse_simple_commands(&cmd, &ShellContext::default()));
        clock.check(&cmd[..20]);
    }
}

/// Asserts that a command line runs `rm x`, and that nothing in it stays unread.
fn runs_rm(cmd: &str) {
    assert!(commands(cmd).contains(&"rm|x".to_owned()), "{cmd}");
    let analysis = read(cmd);
    assert!(analysis.complete, "{cmd}: {:?}", analysis.warnings);
}

#[test]
fn quotes_in_a_brace_expansion_hide_no_command() {
    for cmd in [
        r#"echo ${A:-"}"} ; rm x ; echo ${B:-"}"}"#,
        r#"echo "${A:-"}"}" ; rm x"#,
        r#"echo ${A:-"\"}"} ; rm x ; echo ${B:-"\"}"}"#,
        r#"echo ${A:-"${B:-"}"}"} ; rm x ; echo ${B:-"}"}"#,
        r"echo ${A:-'}'} ; rm x ; echo ${B:-'}'}",
        r"echo ${A:-$'\'}'} ; rm x ; echo ${B:-$'\'}'}",
        r"echo ${A:-\}} ; rm x ; echo ${B:-\}}",
        // Bash counts no plain `{`.
        "echo ${A:-{} ; rm x ; echo }",
        "echo \"${A:-{}\" ; rm x ; echo }",
        "echo ${A:-{a}} ; rm x",
        "echo ${A:-(} ; rm x ; echo ')'",
        "echo \"${A:-'b c'}\" ; rm x",
    ] {
        runs_rm(cmd);
    }
    // A command inside the expansion is reported, and the ones after it are still read.
    for cmd in [
        r#"echo ${A:-$(echo "}")}; rm x"#,
        r#"echo ${A:-`echo "}"`}; rm x"#,
        r#"echo "${A:-$(echo ")}")}"; rm x"#,
        "echo ${A:-$(echo a # }\n)}; rm x",
        "echo ${A:-<(echo })}; rm x",
        // Arithmetic is reported too, because it can hold a command.
        "echo ${A:-$((1 + 2))}; rm x",
    ] {
        let analysis = read(cmd);
        assert!(commands(cmd).contains(&"rm|x".to_owned()), "{cmd}");
        assert_eq!(analysis.warnings, [ShellIssue::HiddenCommand], "{cmd}");
    }
    // Text in quotes is still no command.
    assert_eq!(commands(r#"echo ${A:-"} ; rm x ; "}"#).len(), 1);
    // Bash and sh end these at different places.
    for cmd in [
        r#"echo "${A:-'}" ; rm x ; echo "'}""#,
        r#"echo "${A:-'"'}" ; rm x ; echo "${B:-'"'}""#,
        "echo \"${A:-it's}\" ; rm x",
        r#"echo ${A:-"} ; rm x"#,
    ] {
        assert!(tokenize(cmd).err().is_some(), "{cmd}");
    }
    let deep = format!("echo {}{}", "${A:-".repeat(20_000), "}".repeat(20_000));
    assert!(tokenize(&deep).err().is_some());
}

#[test]
fn bundled_wrapper_flags_hide_no_command() {
    for cmd in [
        "env -iu FOO rm x",
        "env -iuFOO rm x",
        "env -i0C /tmp rm x",
        "env - rm x",
        "env -- A=1 rm x",
        "env --ignore-environment --unset=FOO rm x",
        "timeout -vk 1 5 rm x",
        "timeout -vk1 5 rm x",
        "timeout -- 5 rm x",
        "timeout --foreground --kill-after 1 5 rm x",
        "sudo -nu root rm x",
        "sudo -EH rm x",
        "exec -cla name rm x",
        "nice -10 rm x",
        "ionice -tc 3 rm x",
        "setsid -fw rm x",
        "command -p -- rm x",
        "rtk -v rm x",
    ] {
        runs_rm(cmd);
        assert_eq!(commands(cmd), ["rm|x"], "{cmd}");
    }
    for cmd in [
        "env -iS 'rm x'",
        "env -vS'rm x' y",
        "env -iZ FOO rm x",
        "env --uns FOO rm x",
        "timeout --kill 1 5 rm x",
        "timeout -vz 1 5 rm x",
        "sudo --unknown y rm x",
        "env -$FLAG FOO rm x",
    ] {
        let analysis = read(cmd);
        assert!(!analysis.complete, "{cmd}");
        assert!(analysis.warnings.contains(&ShellIssue::Wrapper), "{cmd}");
    }
    for cmd in [
        "command -v rm",
        "command -pv rm",
        "command -v \"$TOOL\"",
        "env",
        "env -i",
        "env -u FOO",
        "env A=1",
        "timeout 5",
    ] {
        assert!(read(cmd).complete, "{cmd}");
        assert_eq!(read(cmd).commands.len(), 1, "{cmd}");
    }
}

#[test]
fn a_wrapper_that_ends_in_an_unread_word_is_reported() {
    // The shell splits an unquoted value, so each `$NAME` here can hold the command too.
    for cmd in [
        "env -$FLAG",
        "env --$FLAG",
        "env -i$FLAG",
        "env -u$FLAG",
        "env -u $FLAG",
        "env --unset=$FLAG",
        "env A=$VALUE",
        "env -i --unknown-flag",
        "timeout -v$FLAG",
        "timeout -k $AFTER",
        "timeout $ARGS",
        "timeout $ARGS --",
        "sudo -n$FLAG",
        "sudo env -u $FLAG",
        // The `V` belongs to the name of the variable and is no `-V`.
        "command -$VAR rm x",
    ] {
        let analysis = read(cmd);
        assert!(!analysis.complete, "{cmd}");
        assert_eq!(analysis.warnings, [ShellIssue::Wrapper], "{cmd}");
    }
    // A program that is there is found, and a computed option value before it is no reason to warn.
    for cmd in [
        "sudo -u \"$USER\" rm x",
        "env -C \"$DIR\" rm x",
        "timeout \"$LIMIT\" rm x",
    ] {
        runs_rm(cmd);
    }
}

#[test]
fn a_shell_script_is_read_wherever_it_stands() {
    for cmd in [
        "eval -- 'rm x'",
        "eval -- rm x",
        "bash -s arg1 <<'EOF'\nrm x\nEOF",
        "bash -es arg1 <<'EOF'\nrm x\nEOF",
        "bash -s -- arg1 <<'EOF'\nrm x\nEOF",
        "echo 'rm x' | sh -s a b",
        "bash - <<< 'rm x'",
        "bash -o pipefail <<< 'rm x'",
        "bash -O extglob <<< 'rm x'",
        "bash --rcfile /dev/null <<< 'rm x'",
        "bash -c -o pipefail 'rm x'",
        "bash -co pipefail 'rm x' name",
        "bash -euo pipefail -c 'rm x'",
        "bash -noprofile -norc -c 'rm x'",
        "bash +c 'rm x'",
        "bash -c -- 'rm x'",
        "bash -lc 'rm x'",
    ] {
        runs_rm(cmd);
    }
    // After `-c`, the input is not the script. A script file gets the input as data.
    for cmd in ["bash -cs 'ls' <<< 'rm x'", "bash run.sh -s <<< 'rm x'"] {
        assert!(!commands(cmd).contains(&"rm|x".to_owned()), "{cmd}");
    }
    for cmd in [
        "eval -- \"$SCRIPT\"",
        "curl -s url | bash -s arg",
        "bash -$FLAG 'rm x'",
        "zsh -oerrexit -c 'rm x'",
        "bash -o $OPT",
        "bash -O $OPT",
        "bash -eo $OPT",
        "bash --rcfile $RC",
        "bash --init-file $RC",
        "bash --rcfile \"$(cat rc)\"",
    ] {
        let analysis = read(cmd);
        assert!(!analysis.complete, "{cmd}");
        assert!(
            analysis.warnings.contains(&ShellIssue::ComputedScript),
            "{cmd}"
        );
    }
}

#[test]
fn hidden_gh_api_writes_are_found() {
    let is_write = |cmd: &str| {
        // A substitution's own command comes first.
        let commands = read(cmd).commands;
        parse_gh_api(commands.last().expect(cmd).args())
            .unwrap_or_else(|| panic!("{cmd}"))
            .is_write()
    };
    for cmd in [
        "gh api -iX POST repos/o/r/issues/1/comments",
        "gh api -iXPOST repos/o/r/issues/1/comments",
        "gh api -iX=POST repos/o/r/issues/1/comments",
        "gh api -if body=hi repos/o/r/issues/1/comments",
        "gh api -iFbody=hi repos/o/r/issues/1/comments",
        "gh api --$FLAG repos/o/r/issues/1/comments",
        "gh api -$FLAG repos/o/r/issues/1/comments",
        "gh api -i$FLAG repos/o/r/issues/1/comments",
        "gh -$FLAG api user",
        "gh api user $FLAGS",
        "gh api -z user",
        "gh api --unknown user",
        "gh api graphql -f query='{viewer{login}}' -f query='mutation{x}'",
        "gh api graphql -f query='mutation{x}' -f query='{viewer{login}}'",
        "gh api graphql -f query='{viewer{login}}' -F query=@file",
        "gh api graphql -f query='{viewer{login}}' -f \"$FIELD\"",
        "gh api graphql -f query=\"$QUERY\"",
        "gh api graphql -f owner=o",
        "gh api -- graphql",
        // Without quotes, a value can hold more flags.
        "gh api user -H $HDR",
        "gh api user --header=$HDR",
        "gh api user -H Accept:$TYPE",
        "gh api user -H $(header)",
        "gh api user -H $(cat header)",
        "gh api user -q $QUERY",
        "gh api user --cache $AGE",
        "gh api -X GET user -f id=$ID",
        "gh api -X GET user -F id=$ID",
        "gh api graphql -f query='{viewer{login}}' -f id=$ID",
        "gh api graphql -f query='{viewer{login}}' -H $HDR",
        // The first word can be a flag, and then the second one is the endpoint.
        "gh api \"$FLAG\" user",
        "gh api $ARGS user",
    ] {
        assert!(is_write(cmd), "{cmd}");
    }
    for cmd in [
        "gh api -i user",
        "gh api -iX GET user",
        "gh api -iq .login user",
        "gh api -iH Accept:x user",
        "gh api -H \"$AUTH\" user",
        "gh api user -H \"$(cat header)\" -q \"$QUERY\"",
        "gh api -X GET user -f id=\"$ID\"",
        "HDR=Accept:x; gh api user -H $HDR",
        "gh api --include --silent --verbose --cache 1h user",
        "gh api user -- ",
        "gh api graphql -f query='{viewer{login}}' -f owner=\"$OWNER\"",
        "gh api graphql --paginate --slurp -F first=5 -f query='{viewer{login}}'",
    ] {
        assert!(!is_write(cmd), "{cmd}");
    }
    let call = parse_gh_api(&args(["api", "-if", "body=hi", "repos/o/r/issues"])).expect("a call");
    assert_eq!(call.fields, [Arg::literal("body=hi")]);
    let unknown = read("gh api -$FLAG user").commands[0].clone();
    let unknown = parse_gh_api(unknown.args()).expect("a call");
    assert!(unknown.unsure && unknown.fields.is_empty());
    assert_eq!(call.endpoint, Some(Arg::literal("repos/o/r/issues")));
    let is_unsure = |cmd: &str| {
        parse_gh_api(read(cmd).commands[0].args())
            .expect("a call")
            .unsure
    };
    assert!(is_unsure("gh api $ARGS"));
    assert!(is_unsure("gh api repos/$REPO/issues"));
    assert!(!is_unsure("gh api \"repos/$REPO/issues\""));
}

#[test]
fn sed_text_with_a_hidden_script_is_unknown() {
    let written = |cmd: &str| sed_written_text(read(cmd).commands[0].args());
    for cmd in [
        "sed -i -e s/a/b/ -nf evil.sed x",
        "sed -i -e s/a/b/ -nfevil.sed x",
        "sed -i -e s/a/b/ --file=evil.sed x",
        "sed -i -e s/a/b/ --fil evil.sed x",
        "sed -i -e s/a/b/ --expr=s/c/d/ x",
        "sed -i -e s/a/b/ \"$EXTRA\" x",
        "sed -i -e s/a/b/ -n$EXTRA x",
        "sed -i -e s/a/b/ x$EXTRA",
        "sed -i -e s/a/b/ \"$(cat list)\"",
        "sed -i -e s/a/b/ *",
        "sed -i -e \"$SCRIPT\" x",
        "sed -i -e s/a/b/ -e",
        "sed -i x --expression",
        "sed -i s/a/b/e x",
        "sed -i -y s/a/b/ x",
        "sed -i -e s/a/b/ --line-length= -f evil.sed x",
        "sed -i -e s/a/b/ --expression= -f evil.sed x",
        "sed -i --expression= s/a/b/ x",
        "sed -i -e s/a/b/ -l $LENGTH x",
    ] {
        assert_eq!(written(cmd), None, "{cmd}");
    }
    for (cmd, expected) in [
        ("sed -i -ne s/a/b/p -Ees/c/d/ x", &["b", "d"][..]),
        ("sed -ni s/a/b/ x", &["b"]),
        ("sed -i.bak -E s/a/b/ x", &["b"]),
        ("sed -ife s/a/b/ x", &["b"]),
        ("sed -i -l 5 s/a/b/ x", &["b"]),
        ("sed -i -l5 s/a/b/ x", &["b"]),
        ("sed -i --line-length= s/a/b/ x", &["b"]),
        ("sed -i --expression=s/a/b/ x", &["b"]),
        ("sed --in-place=.f --quiet s/a/b/ x", &["b"]),
        ("sed -i s/a/b/ docs/*.md", &["b"]),
        ("sed -i -e s/a/b/ -- \"$FILE\" -f", &["b"]),
        ("sed -i -- s/a/b/ \"$FILE\"", &["b"]),
    ] {
        let expected = expected.iter().map(|&text| text.to_owned()).collect();
        assert_eq!(written(cmd), Some(expected), "{cmd}");
    }
}

#[test]
fn sed_in_place_files_are_found_after_any_option() {
    for cmd in [
        "sed -i -nes/a/b/p x",
        "sed -i -ne s/a/b/p x",
        "sed -i -Ees/a/b/ x",
        "sed -i -nfevil.sed x",
        "sed -i -nf evil.sed x",
        "sed -i -f evil.sed x",
        "sed -i --file evil.sed x",
        "sed -i --file=evil.sed x",
        "sed -i --expression s/a/b/ x",
        "sed -i --expression= x",
        "sed -i -l 60 's/a/b/' x",
        "sed -i -l60 s/a/b/ x",
        "sed -i -nl 60 s/a/b/ x",
        "sed -i --line-length 60 s/a/b/ x",
        "sed -i --line-length= s/a/b/ x",
        // GNU `sed` takes a short form of a long name.
        "sed -i --expr=s/a/b/ x",
        "sed -i --fil evil.sed x",
        "sed --in-pl=.bak s/a/b/ x",
        "sed s/a/b/ x -i",
        "sed -l 5 -ni s/a/b/ x",
        "sed -ife s/a/b/ x",
    ] {
        assert_eq!(writes(cmd), ["/work/x"], "{cmd}");
    }
    // Here `-i` is the value of an option or the name of a file.
    for cmd in [
        "sed -e -i x",
        "sed -l -i s/a/b/ x",
        "sed -fi x",
        "sed -n -e s/a/b/p -- x -i",
    ] {
        assert_eq!(writes(cmd), [""; 0], "{cmd}");
    }
    // An unknown option or a computed `-i`/`-l` value can hold the script or split into one, so no plain word is left out.
    for cmd in [
        "sed -i -y s/a/b/ x",
        "sed -i --unknown=s/a/b/ x",
        "sed -yi x",
        "sed -i -l $LEN x",
        "sed -i -l$LEN x",
        "sed -i -nl$LEN x",
        "sed -i --line-length $LEN x",
        "sed -i --line-length=$LEN x",
        "sed -i$SUF x",
        "sed --in-place=$SUF x",
    ] {
        assert!(writes(cmd).contains(&"/work/x".to_owned()), "{cmd}");
    }
}

#[test]
fn commands_that_can_run_side_by_side_overlap() {
    for cmd in [
        "a | b",
        "a |& b",
        "a | { true; b; }",
        "(a; true) | b",
        "sh -c 'a | b'",
        "a & b",
        "a && true & b",
        "for i in 1 2; do a; b; done",
        "true <(a) <(b)",
        "f() { a; }; b; f",
    ] {
        let analysis = read(cmd);
        let at = |name| {
            let is_it = |command: &SimpleCommand| command.name() == Some(name);
            analysis.commands.iter().position(is_it).expect(name)
        };
        assert!(analysis.may_overlap(at("a"), at("b")), "{cmd}");
    }
    for cmd in [
        "a; b",
        "a\nb",
        "a && b",
        "a || b",
        "a | c; b",
        "a && c | b",
        "{ a; b; } | c",
        "sh -c 'a; b'",
        "f() { c; }; a; b",
        "a 'x & y do done' && b",
    ] {
        let analysis = read(cmd);
        let at = |name| {
            let is_it = |command: &SimpleCommand| command.name() == Some(name);
            analysis.commands.iter().position(is_it).expect(name)
        };
        assert!(!analysis.may_overlap(at("a"), at("b")), "{cmd}");
    }
}

#[test]
fn a_gh_post_tells_its_computed_target_from_other_words() {
    let post = |cmd: &str| {
        let analysis = read(cmd);
        parse_gh_post(analysis.commands[0].args()).expect("a post")
    };
    let quoted = post("gh pr edit \"$PR\" --add-label \"$LABEL\"");
    let target = quoted.computed_target.expect("a target");
    assert_eq!((target.text.as_str(), quoted.unsure), ("$PR", false));
    let attached = post("gh pr edit 3 --title=\"$TITLE\"");
    assert!(attached.title.is_some_and(|title| title.known().is_none()) && !attached.unsure);
    for cmd in [
        "gh pr edit $PR",
        "gh pr edit \"$PR\" \"$X\"",
        "gh pr edit 3 \"$X\"",
        "gh pr edit 3 --title $TITLE",
        "gh pr edit 3 --milestone $NAME",
        "gh pr edit 3 -m$NAME",
        "gh pr create \"$X\"",
        "gh -R $REPO pr edit 3",
        "gh -R$REPO pr edit 3",
    ] {
        let post = post(cmd);
        assert!(post.unsure && post.computed_target.is_none(), "{cmd}");
    }
}

#[test]
fn double_bracket_redirections_stay_in_their_stage() {
    assert_eq!(read("[[ 1 == 1 ]]").commands.len(), 0);
    assert_eq!(writes("[[ 1 == 1 ]] > x"), ["/work/x"]);
    let piped = read("a | [[ 1 == 1 ]] > x");
    assert_eq!(piped.commands.len(), 2);
    assert!(piped.may_overlap(0, 1));
    let seq = read("a; [[ 1 == 1 ]] > x");
    assert_eq!(seq.commands.len(), 2);
    assert!(!seq.may_overlap(0, 1));
}

#[test]
fn a_gh_post_tells_its_base() {
    let base = |cmd: &str| {
        let analysis = read(cmd);
        let post = parse_gh_post(analysis.commands[0].args()).expect("a post");
        post.base.map(|base| base.known().unwrap_or("?").to_owned())
    };
    for (cmd, expected) in [
        ("gh pr create --base main", Some("main")),
        ("gh pr new --base=main -t x", Some("main")),
        ("gh pr create -dB main", Some("main")),
        ("gh pr create -B=one -Btwo", Some("two")),
        ("gh pr create --base \"$BASE\"", Some("?")),
        ("gh pr create --title t", None),
        ("gh pr create --body '--base=x' --title -B", None),
    ] {
        assert_eq!(base(cmd).as_deref(), expected, "{cmd}");
    }
}

#[test]
fn only_a_post_to_the_pulls_of_a_repository_opens_one() {
    let creates = |cmd: &str| {
        parse_gh_api(read(cmd).commands[0].args()).is_some_and(|call| call.creates_pull_request())
    };
    for cmd in [
        "gh api repos/o/r/pulls -f title=x",
        "gh api -X POST /repos/o/r/pulls --input body.json",
        "gh api --method=post 'repos/{owner}/{repo}/pulls?x=1'",
        "gh api https://api.github.com/repos/o/r/pulls -f title=x",
        "gh api \"repos/$REPO/pulls\" -f title=x",
        "gh api repos/$OWNER/$NAME/pulls -F draft=true",
    ] {
        assert!(creates(cmd), "{cmd}");
    }
    for cmd in [
        "gh api repos/o/r/pulls",
        "gh api -X GET repos/o/r/pulls -f state=open",
        "gh api repos/o/r/pulls/7/comments -f body=x",
        "gh api repos/o/pulls -f title=x",
        "gh api repos/o/pulls/issues -f title=x",
        "gh api repos/o/r/issues -f title=repos/o/r/pulls",
        "gh api \"$ENDPOINT\" -f title=x",
        "gh api -X \"$METHOD\" repos/o/r/pulls",
        "gh api graphql -f query=pulls",
    ] {
        assert!(!creates(cmd), "{cmd}");
    }
}

#[test]
fn the_script_of_a_shell_comes_after_its_options() {
    let script = |cmd: &str| {
        let analysis = read(cmd);
        let (script, args) = analysis.commands[0].script()?;
        Some((script.text.clone(), args.len()))
    };
    for cmd in [
        "bash x.sh a b",
        "/bin/sh -e -- x.sh a b",
        "timeout 5 bash -eo pipefail --norc x.sh a b",
    ] {
        assert_eq!(script(cmd), Some(("x.sh".to_owned(), 2)), "{cmd}");
    }
    for cmd in ["bash -c x.sh a", "bash -s x.sh", "bash", "python3 x.sh"] {
        assert_eq!(script(cmd), None, "{cmd}");
    }
}

#[test]
fn env_takes_a_file() {
    assert_eq!(
        commands("env -f .env --file=x --unset A gh pr list"),
        ["gh|pr|list"]
    );
}

#[test]
fn gh_api_allow_escape_sequences_is_a_switch() {
    for cmd in [
        "gh api --allow-escape-sequences user",
        "gh api --allow-escape-sequences=true user",
        "gh api --allow-escape-sequences=false user",
    ] {
        let call = parse_gh_api(read(cmd).commands[0].args()).expect("a call");
        assert!(
            !call.unsure && !call.unknown_option && !call.is_write(),
            "{cmd}"
        );
    }
    let write =
        read("gh api --allow-escape-sequences -f body='Ships 2.1.0' repos/o/r/issues/1/comments");
    let call = parse_gh_api(write.commands[0].args()).expect("a call");
    assert!(!call.unsure && !call.unknown_option && call.is_write());
    assert_eq!(call.fields, [Arg::literal("body=Ships 2.1.0")]);
    assert_eq!(
        call.endpoint,
        Some(Arg::literal("repos/o/r/issues/1/comments"))
    );
    let help = read("gh api --allow-escape-sequences repos/o/r/pulls -f title=t --help");
    assert!(
        !parse_gh_api(help.commands[0].args())
            .expect("a call")
            .creates_pull_request()
    );
}

#[test]
fn gh_api_records_a_plain_unknown_option() {
    for cmd in [
        "gh api --new-option user",
        "gh api --new-option=1 user",
        "gh api -z user",
        "gh api -iz user",
        "gh api -i=true user",
        "gh api -h=false user",
        "gh api --new-option -H $HDR user",
        "gh api --$NAME --new-option user",
    ] {
        let call = parse_gh_api(read(cmd).commands[0].args()).expect("a call");
        assert!(
            call.unsure && call.unknown_option && call.is_write(),
            "{cmd}"
        );
    }
    // Computed option words and unknown options before `api` keep `unknown_option` clear.
    for cmd in [
        "gh api --allow-escape-sequences=$S user",
        "gh api --allow-escape-sequences=\"$S\" user",
        "gh --allow-escape-sequences=$S api user",
        "gh api --$NAME user",
        "gh api \"--$NAME\" user",
        "gh api --new-option=$X user",
        "gh api --new-option=\"$X\" user",
        "gh api -i$X user",
        "gh api \"-i$X\" user",
        "gh api -i=$X user",
        "gh --new-option api user",
        "gh -z api user",
        "gh -i=true api user",
    ] {
        let call = parse_gh_api(read(cmd).commands[0].args()).expect("a call");
        assert!(
            call.unsure && !call.unknown_option && call.is_write(),
            "{cmd}"
        );
    }
    // An unknown option can take `--help` as its value, so the call still counts as one that creates a PR.
    let help = read("gh api --new-option repos/o/r/pulls -f title=t --help");
    assert!(
        parse_gh_api(help.commands[0].args())
            .expect("a call")
            .creates_pull_request()
    );
}

fn reading_texts(cmd: &str) -> Vec<String> {
    let analysis = read(cmd);
    let args = analysis.commands[0].args();
    let readings = gh_readings(args);
    assert!(!readings.is_too_many(), "{cmd}");
    readings
        .iter()
        .map(|slice| {
            slice
                .iter()
                .map(|arg| arg.text.as_str())
                .collect::<Vec<_>>()
                .join("|")
        })
        .collect()
}

#[test]
fn gh_readings_moves_the_command_first_without_dropping_today() {
    // Already command-first calls and non-parsed commands yield only the original slice.
    for cmd in [
        "gh",
        "gh pr",
        "gh pr create --title T --body B",
        "gh api repos/o/r/issues/1/comments -f body=hi",
        "gh --help",
        "gh \"$@\"",
        "gh -- issue comment 1",
        "gh auth --help",
    ] {
        let analysis = read(cmd);
        let args = analysis.commands[0].args();
        let readings = gh_readings(args);
        assert!(!readings.is_too_many(), "{cmd}");
        assert_eq!(readings.iter().collect::<Vec<_>>(), vec![args], "{cmd}");
    }

    // The five calls under Why, plus `--body=` and `-b` variants, yield today's reading first and command-first next.
    for (cmd, expected_first) in [
        (
            "gh --body 'Fixed in 2.1.0' issue comment 1",
            "issue|comment|--body|Fixed in 2.1.0|1",
        ),
        (
            "gh --body='Fixed in 2.1.0' issue comment 1",
            "issue|comment|--body=Fixed in 2.1.0|1",
        ),
        (
            "gh -b 'Fixed in 2.1.0' issue comment 1",
            "issue|comment|-b|Fixed in 2.1.0|1",
        ),
        (
            "gh issue --body 'Fixed in 2.1.0' comment 1",
            "issue|comment|--body|Fixed in 2.1.0|1",
        ),
        (
            "gh issue --body='Fixed in 2.1.0' comment 1",
            "issue|comment|--body=Fixed in 2.1.0|1",
        ),
        (
            "gh issue -b 'Fixed in 2.1.0' comment 1",
            "issue|comment|-b|Fixed in 2.1.0|1",
        ),
        (
            "gh --silent repos/o/r/issues/1/comments api -f body='Fixed in 2.1.0'",
            "api|--silent|repos/o/r/issues/1/comments|-f|body=Fixed in 2.1.0",
        ),
        (
            "gh '' pr comment --body 'Fixed in 2.1.0'",
            "pr|comment||--body|Fixed in 2.1.0",
        ),
        (
            "gh $REPO_FLAG issue comment 1 --body 'Fixed in 2.1.0'",
            "issue|comment|$REPO_FLAG|1|--body|Fixed in 2.1.0",
        ),
    ] {
        let got = reading_texts(cmd);
        assert!(got.len() >= 2, "{cmd}: {got:?}");
        assert!(
            got[1..].iter().any(|text| text == expected_first),
            "{cmd}: want {expected_first} in {got:?}"
        );
    }
}

#[test]
fn gh_readings_handles_empty_values_flags_and_computed_words() {
    // Edge cases: empty values, `--`, `--help`, `--version`, lone `-`, single letter plain and computed, splitting values.
    for (cmd, expected_first) in [
        (
            "gh --body '' --body x issue comment 1",
            "issue|comment|--body||--body|x|1",
        ),
        ("gh -b'' x issue comment 1", "issue|comment|-b|x|1"),
        ("gh --body -- issue comment 1", "issue|comment|--body|--|1"),
        ("gh --help issue comment 1", "issue|comment|--help|1"),
        ("gh issue --help comment 1", "issue|comment|--help|1"),
        ("gh --version issue comment 1", "issue|comment|--version|1"),
        (
            "gh issue --version x comment 1",
            "issue|comment|--version|x|1",
        ),
        ("gh - pr comment --body x", "pr|comment|-|--body|x"),
        ("gh pr - comment --body x", "pr|comment|-|--body|x"),
        ("gh -bx issue comment 1", "issue|comment|-bx|1"),
        (
            "gh -R\"$R\" o/r issue comment 1",
            "issue|comment|-R$R|o/r|1",
        ),
        (
            "gh --body $B x issue comment 1",
            "issue|comment|--body|$B|x|1",
        ),
        (
            "gh --body \"$@\" x issue comment 1",
            "issue|comment|--body|$@|x|1",
        ),
        (
            "gh --body \"${A[@]}\" x issue comment 1",
            "issue|comment|--body|${A[@]}|x|1",
        ),
        (
            "gh --repo=\"$R\" issue comment 1",
            "issue|comment|--repo=$R|1",
        ),
        (
            "gh --body=$X x issue comment 1",
            "issue|comment|--body=$X|x|1",
        ),
        (
            "gh -cb --version pr 1 review --body x",
            "pr|review|-cb|--version|1|--body|x",
        ),
        (
            "gh -cb \"$X\" pr 1 review --body x",
            "pr|review|-cb|$X|1|--body|x",
        ),
        (
            "gh -cb --version -c review pr 1 --body x",
            "pr|review|-cb|--version|-c|1|--body|x",
        ),
    ] {
        let got = reading_texts(cmd);
        assert!(
            got[1..].iter().any(|text| text == expected_first),
            "{cmd}: want {expected_first} in {got:?}"
        );
    }

    // `--version` in front of the first word leaves `x` as the command; quoted non-splitting `--body "$B"` consumes only `"$B"`.
    for (cmd, absent) in [
        ("gh --version x issue comment 1", "issue|comment"),
        ("gh issue --version comment 1", "issue|comment"),
        ("gh --body='' x issue comment 1", "issue|comment"),
        ("gh --body \"$B\" x issue comment 1", "issue|comment"),
        ("gh --body=\"$B\" x issue comment 1", "issue|comment"),
    ] {
        let got = reading_texts(cmd);
        assert!(
            !got[1..].iter().any(|text| text.starts_with(absent)),
            "{cmd}: unexpected {absent} in {got:?}"
        );
    }
    // Quoted `--repo="$R"` does not branch into taking `issue`.
    assert_eq!(reading_texts("gh --repo=\"$R\" issue comment 1").len(), 2);
}

#[test]
fn gh_readings_bounds_branching_and_runs_in_linear_time() {
    let clock = CpuClock::start();
    // Plain words that are no parsed `gh` command do not count toward the limit.
    let non_commands = (1..=9)
        .map(|i| format!("$A{i} w{i}"))
        .collect::<Vec<_>>()
        .join(" ");
    let non_commands = read(&format!("gh {non_commands}"));
    let readings = gh_readings(non_commands.commands[0].args());
    assert!(!readings.is_too_many());
    assert_eq!(readings.iter().count(), 1);

    let helm_like = (1..=9)
        .map(|i| format!("--set key{i} \"$V{i}\""))
        .collect::<Vec<_>>()
        .join(" ");
    let helm_like = read(&format!("\"$BIN\" {helm_like} deploy"));
    let readings = gh_readings(helm_like.commands[0].args());
    assert!(!readings.is_too_many());
    assert_eq!(readings.iter().count(), 1);

    // 5 repeated `$A issue $B comment` groups give 25 command-first readings (<= MAX_GH_READINGS);
    // 6 give 36 (> MAX_GH_READINGS).
    const { assert!(25 <= MAX_GH_READINGS && 36 > MAX_GH_READINGS) };
    let make_posts = |n: usize| {
        let groups = (1..=n)
            .map(|i| format!("$A{i} issue $B{i} comment"))
            .collect::<Vec<_>>()
            .join(" ");
        format!("gh {groups}")
    };
    let at_limit = read(&make_posts(5));
    let readings = gh_readings(at_limit.commands[0].args());
    assert!(!readings.is_too_many());
    assert_eq!(readings.iter().count(), 1 + 25);

    let over_limit = read(&make_posts(6));
    let readings = gh_readings(over_limit.commands[0].args());
    assert!(readings.is_too_many());
    // TooMany still yields the original slice so callers keep today's refusal reason.
    assert_eq!(readings.iter().count(), 1);

    // The `api` limit check inside the loop is reachable after post groups fill the budget.
    const { assert!(4 * 8 == MAX_GH_READINGS) };
    let issues = (1..=4)
        .map(|i| format!("$A{i} issue"))
        .collect::<Vec<_>>()
        .join(" ");
    let comments = (1..=8)
        .map(|i| format!("$B{i} comment"))
        .collect::<Vec<_>>()
        .join(" ");
    let full = read(&format!("gh {issues} {comments}"));
    let readings = gh_readings(full.commands[0].args());
    assert!(!readings.is_too_many());
    assert_eq!(readings.iter().count(), 1 + MAX_GH_READINGS);
    let plus_api = read(&format!("gh {issues} {comments} $C api"));
    assert!(gh_readings(plus_api.commands[0].args()).is_too_many());

    let many_api = format!("gh{}", " $X api".repeat(MAX_GH_READINGS + 1));
    let many_api = read(&many_api);
    assert!(gh_readings(many_api.commands[0].args()).is_too_many());

    // Consecutive computed words deduplicate to linear time without hitting the limit.
    let chain = format!("gh{} issue comment 1", " $A".repeat(10_000));
    let chain = read(&chain);
    let readings = gh_readings(chain.commands[0].args());
    assert!(!readings.is_too_many());
    assert_eq!(readings.iter().count(), 2);
    clock.check("gh_readings 10_000 computed words");
}
