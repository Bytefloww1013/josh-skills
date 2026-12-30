#!/usr/bin/env python3
"""Tests for erosion_scan.py. Standard library only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "erosion_scan.py"
# No GIT_* variable and no user or system Git config reaches the test repos or the scan.
ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}
SWALLOW = "def greet():\n    try:\n        return 'hello'\n    except Exception:\n        pass\n"


def git(repo, *args):
    res = subprocess.run(["git", "-C", str(repo), *args], env=ENV, check=True, capture_output=True)
    return res.stdout


def write(root, files):
    """Write each file. None deletes it."""
    for name, content in files.items():
        path = root / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())


def commit(root, message):
    git(root, "add", "-A")
    git(root, "commit", "-m", message)


def make_repo(root, adr_rel="docs/adr", branch="feature/issue42-demo", base=None, change=None, config=None):
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-b", "main")
    write(root, {"src/app.py": "def greet():\n    return 'hi'\n"} if base is None else base)
    if adr_rel:
        write(root, {f"{adr_rel}/0001-demo.md": adr("Scope: src/**")})
    commit(root, "base commit")
    git(root, "checkout", "-b", branch)
    write(root, {"src/app.py": SWALLOW} if change is None else change)
    commit(root, "branch change")
    for key, value in (config or {}).items():
        git(root, "config", key, value)
    return root


def adr(scope):
    return f"# 1. Demo decision\n\nStatus: Accepted\n{scope}\n\n## Decision\n\nKeep greetings simple.\n"


class ScanTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def run_scan(self, *args, env=None, stdin=b"", cwd=None):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], env={**ENV, **(env or {})},
                              input=stdin, cwd=cwd or self.tmp, capture_output=True)

    def scan(self, *args, **kwargs):
        res = self.run_scan(*args, "--json", **kwargs)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return json.loads(res.stdout)

    def text(self, *args, **kwargs):
        res = self.run_scan(*args, **kwargs)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return res.stdout.decode()

    def assert_fails(self, res, *words):
        self.assertNotEqual(res.returncode, 0, res.stdout.decode())
        stderr = res.stderr.decode()
        self.assertNotIn("Traceback", stderr)
        for word in words:
            self.assertIn(word, stderr)

    def assert_fails_without_the_value(self, res, *words):
        """Error text can reach a public review, so it names the option and not what the user gave."""
        self.assert_fails(res, *words)
        self.assertNotIn("SECRET", res.stderr.decode())
        self.assertNotIn("fatal:", res.stderr.decode())

    def code_paths(self, data):
        return sorted(p for area in data["scope_check"]["areas"].values() for p in area["code"])


class ErosionScanTests(ScanTestCase):
    def test_help_has_no_side_effects(self):
        res = self.run_scan("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(b"erosion_scan.py", res.stdout)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_scan_writes_nothing_beside_the_scripts(self):
        env = {k: v for k, v in ENV.items() if k != "PYTHONDONTWRITEBYTECODE"}
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        for path in SCRIPT.parent.glob("*.py"):
            (scripts / path.name).write_bytes(path.read_bytes())
        before = sorted(os.listdir(scripts))
        subprocess.run([sys.executable, str(scripts / "erosion_scan.py"), "--help"], env=env, check=True, capture_output=True)
        self.assertEqual(sorted(os.listdir(scripts)), before)

    def test_text_and_json_output_with_adr(self):
        repo = make_repo(self.tmp / "repo")
        body = self.tmp / "pr-body.md"
        body.write_text("Closes #99\n", encoding="utf-8")
        args = ("--repo", repo, "--base", "main", "--body", body, "--issue", "100")

        text = self.text(*args)
        self.assertIn("== diff_scan\n", text)
        self.assertIn("\n== scope_check\n", text)
        self.assertIn("\n== adr_match\n", text)
        for expected in ("#42", "#99", "#100", "1. Demo decision", "[swallow] 1"):
            self.assertIn(expected, text)

        data = self.scan(*args)
        self.assertEqual(set(data), {"diff_scan", "scope_check", "adr_match"})
        self.assertEqual(data["diff_scan"]["size"]["files"], 1)
        self.assertEqual(data["scope_check"]["linked_issues"], ["#42", "#99", "#100"])
        self.assertEqual(len(data["adr_match"]["matching"]), 1)

    def test_no_adr_folder_is_named_as_skipped(self):
        data = self.scan("--repo", make_repo(self.tmp / "repo", adr_rel=None))
        self.assertIn("skipped", data["adr_match"])

    def test_explicit_missing_adr_or_rules_dir_exits_nonzero(self):
        repo = make_repo(self.tmp / "repo")
        for option in ("--adr-dir", "--rules-dir"):
            with self.subTest(option):
                self.assert_fails_without_the_value(self.run_scan("--repo", repo, option, "does/not/SECRET"), option)

    def test_unknown_base_and_missing_body_exit_nonzero(self):
        repo = make_repo(self.tmp / "repo")
        for args in ((), ("--branch", "x")):
            self.assert_fails_without_the_value(self.run_scan("--repo", repo, "--base", "SECRET", *args), "--base")
        self.assert_fails_without_the_value(self.run_scan("--repo", repo, "--body", self.tmp / "SECRET.md"), "--body")

    def test_unusable_repo_names_the_option(self):
        plain = self.tmp / "SECRET"
        self.assert_fails_without_the_value(self.run_scan("--repo", plain), "--repo")
        self.assert_fails_without_the_value(self.run_scan("--repo", "SECRET" * 50), "--repo")
        repo = make_repo(self.tmp / "repo")
        for option in ("--adr-dir", "--rules-dir"):
            self.assert_fails_without_the_value(self.run_scan("--repo", repo, option, "SECRET" * 50), option)
        plain.mkdir()
        for args in ((), ("--branch", "x")):
            res = self.run_scan("--repo", plain, *args)
            self.assert_fails_without_the_value(res, "--repo")
            self.assertNotIn("--base", res.stderr.decode())

    def test_usage_errors_do_not_print_the_value(self):
        for args, words in ((("--nope=SECRET",), ()), (("SECRET",), ()), (("--a=SECRET",), ("not an option",)),
                            (("--bas=SECRET",), ("not an option",)), (("--json=SECRET",), ("--json",)),
                            (("--issue",), ("--issue", "expected one argument")), (("--diff", "-", "--base", "SECRET"), ("--diff", "--base"))):
            with self.subTest(args):
                res = self.run_scan(*args)
                self.assertEqual(res.returncode, 2)
                self.assert_fails_without_the_value(res)
                error = res.stderr.decode().split("error: ")[1]
                for word in words:
                    self.assertIn(word, error)

    def test_missing_git_is_named(self):
        res = self.run_scan("--repo", make_repo(self.tmp / "repo"), env={"PATH": str(self.tmp)})
        self.assert_fails(res, "Git", "PATH")

    def test_empty_change_exits_zero(self):
        data = self.scan("--repo", make_repo(self.tmp / "repo"), "--base", "HEAD")
        self.assertEqual(data["diff_scan"]["size"]["files"], 0)
        self.assertEqual(data["scope_check"]["files"], 0)
        self.assertNotIn("unread", data["diff_scan"])

    def test_history_signals(self):
        name = 'src/é".py'
        repo = make_repo(self.tmp / "repo", base={name: "a = 0\n", "src/pair.py": "b = 0\n"}, change={"x.py": "x = 1\n"})
        for i in range(1, 5):
            write(repo, {name: f"a = {i}\n", "src/pair.py": f"b = {i}\n"})
            commit(repo, f"together {i}")
        write(repo, {name: "a = 9\n"})
        commit(repo, "alone")
        git(repo, "config", "color.ui", "always")
        data = self.scan("--repo", repo, "--base", "HEAD~1")["diff_scan"]
        self.assertEqual(data["hotspots"], [{"file": name, "commits": 6}])
        self.assertEqual([m["usually_changes_with"] for m in data["cochange_missing"]], ["src/pair.py"])


class GitVariableTests(ScanTestCase):
    """Git sets GIT_DIR and others for its own hooks. They must not point the scan at another repository (#217)."""

    def test_the_folder_decides_and_not_the_variables(self):
        repo = make_repo(self.tmp / "repo")
        linked = self.tmp / "linked"
        git(repo, "worktree", "add", "-b", "feature/issue43-linked", str(linked))
        other = make_repo(self.tmp / "other", branch="feature/issue7-other", change={"other.py": SWALLOW})
        redirects = {"GIT_DIR": other / ".git", "GIT_WORK_TREE": other, "GIT_INDEX_FILE": other / ".git/index",
                     "GIT_COMMON_DIR": other / ".git", "GIT_OBJECT_DIRECTORY": other / ".git/objects"}
        for root, issue in ((repo, "#42"), (linked, "#43")):
            for env in ({"GIT_DIR": redirects["GIT_DIR"]}, redirects):
                for args in ((), ("--repo", root)):
                    with self.subTest(root=root.name, variables=list(env), args=args):
                        data = self.scan(*args, "--base", "main", env=env, cwd=root / "src")
                        self.assertEqual(self.code_paths(data), ["src/app.py"])
                        self.assertEqual(data["scope_check"]["linked_issues"], [issue])


class GitSettingTests(ScanTestCase):
    """A user's Git settings do not change what the scan reads."""

    def assert_same_scan(self, env=None, config=None):
        plain = make_repo(self.tmp / "plain")
        hostile = make_repo(self.tmp / "hostile", config=config)
        expected, got = self.scan("--repo", plain), self.scan("--repo", hostile, env=env)
        self.assertEqual(expected["diff_scan"]["size"]["files"], 1)
        self.assertEqual(got, expected)

    def test_color_always(self):
        self.assert_same_scan(config={"color.ui": "always"})

    def test_external_diff_setting(self):
        self.assert_same_scan(config={"diff.external": "true"})

    def test_external_diff_variable(self):
        self.assert_same_scan(env={"GIT_EXTERNAL_DIFF": "true"})

    def test_no_prefix(self):
        self.assert_same_scan(config={"diff.noprefix": "true"})

    def test_many_settings_with_a_rename(self):
        code = "first = 1\nsecond = 2\nthird = 3\n\nfourth = 4\n"
        base, change = {"src/app.py": code}, {"src/app.py": None, "lib/app.py": code + "fifth = 5  # noqa\n"}
        config = {"diff.renames": "false", "diff.srcPrefix": "x/", "diff.dstPrefix": "yy/", "diff.mnemonicPrefix": "true",
                  "diff.suppressBlankEmpty": "true", "core.quotePath": "true", "color.diff": "always", "diff.context": "9"}
        plain = self.scan("--repo", make_repo(self.tmp / "plain", base=base, change=change))
        self.assertEqual(self.code_paths(plain), ["lib/app.py"])
        self.assertEqual(plain["diff_scan"]["signals"]["suppress"][0]["line"], 6)
        self.assertEqual(self.scan("--repo", make_repo(self.tmp / "hostile", base=base, change=change, config=config)), plain)

    def test_relative_setting_in_a_subfolder(self):
        repo = make_repo(self.tmp / "repo", change={"src/app.py": SWALLOW, "web/b.py": "b = 1\n"}, config={"diff.relative": "true"})
        self.assertEqual(self.code_paths(self.scan("--repo", repo / "src")), ["src/app.py", "web/b.py"])

    def test_attribute_driver_and_textconv(self):
        change = {"src/app.py": SWALLOW, ".gitattributes": "*.py diff=demo\n"}
        plain = make_repo(self.tmp / "plain", change=change)
        for key, value in (("command", "true"), ("textconv", "wc -c")):
            with self.subTest(key):
                hostile = make_repo(self.tmp / key, change=change, config={f"diff.demo.{key}": value})
                self.assertEqual(self.scan("--repo", hostile), self.scan("--repo", plain))

    def test_submodule_settings(self):
        for key, value in (("diff.submodule", "log"), ("diff.ignoreSubmodules", "all")):
            with self.subTest(key):
                repo = make_repo(self.tmp / key, config={key: value})
                git(repo, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",vendored")
                git(repo, "commit", "-m", "add a submodule")
                data = self.scan("--repo", repo)
                self.assertEqual(data["diff_scan"]["size"]["files"], 2)
                self.assertEqual(self.code_paths(data), ["src/app.py", "vendored"])


class DiffReaderTests(ScanTestCase):
    def added_noqa(self, before, after, name="src/app.py"):
        """Scan a one-file change and return its size and its suppression findings."""
        repo = make_repo(self.tmp / "repo", base={name: before}, change={name: after})
        data = self.scan("--repo", repo)["diff_scan"]
        return data["size"], [(s["file"], s["line"]) for s in data["signals"].get("suppress", [])]

    def test_deleted_sql_comment_is_counted(self):
        size, _ = self.added_noqa("-- note\nselect 1;\n", "select 1;\n", name="db/q.sql")
        self.assertEqual((size["added"], size["removed"]), (0, 1))

    def test_added_plus_plus_line_is_counted(self):
        size, found = self.added_noqa("a\n", "a\n++ x\nb  # noqa\n")
        self.assertEqual((size["added"], found), (2, [("src/app.py", 3)]))

    def test_added_line_cannot_rename_the_file(self):
        size, found = self.added_noqa("a\n", "a\n++ b/other/z.py\nb  # noqa\n")
        self.assertEqual((size["areas"], found), ({"src": 1}, [("src/app.py", 3)]))

    def test_control_characters_do_not_split_a_line(self):
        size, found = self.added_noqa("a\n", "a\nx\f+y\u2028+z\r+w\nb  # noqa\n")
        self.assertEqual((size["added"], found), (2, [("src/app.py", 3)]))

    def test_no_newline_at_end_of_file(self):
        size, found = self.added_noqa("a", "a\nb  # noqa")
        self.assertEqual((size["added"], size["removed"], found), (2, 1, [("src/app.py", 2)]))

    def test_unusual_file_names(self):
        for name in ("src/é.py", "src/my file.py", 'src/a"b.py', "src/tab\there.py", "src/a b/src/a.py", "src/x\\y.py"):
            with self.subTest(name):
                tmp = tempfile.mkdtemp(dir=self.tmp)
                repo = make_repo(Path(tmp) / "repo", change={name: "x = 1  # noqa\n"})
                data = self.scan("--repo", repo)
                self.assertEqual(data["diff_scan"]["signals"]["suppress"][0]["file"], name)
                self.assertEqual(self.code_paths(data), [name])
                self.assertEqual(data["adr_match"]["matching"][0]["matched_files"], [name])

    def test_file_name_that_is_not_utf8(self):
        repo = make_repo(self.tmp / "repo", config={"core.quotePath": "false"})
        blob = git(repo, "hash-object", "-w", "src/app.py").strip()
        subprocess.run(["git", "-C", str(repo), "update-index", "-z", "--index-info"], env=ENV, check=True,
                       input=b"100644 " + blob + b"\tsrc/\xff.py\0")
        git(repo, "commit", "-m", "add a name that is not UTF-8")
        self.assertEqual(self.code_paths(self.scan("--repo", repo)), ["src/app.py", "src/\ufffd.py"])

    def test_changes_without_a_hunk(self):
        repo = make_repo(self.tmp / "repo", base={"src/a b/old.py": "a\nb\nc\n", "src/gone.py": "x\n", "src/run.sh": "echo\n"},
                         change={"src/a b/old.py": None, "src/new é.py": "a\nb\nc\n", "src/gone.py": None,
                                 "src/empty.py": "", "src/logo.bin": b"\0\1\2"})
        git(repo, "update-index", "--chmod=+x", "src/run.sh")
        git(repo, "commit", "-m", "mode")
        data = self.scan("--repo", repo)
        self.assertEqual(self.code_paths(data), ["src/empty.py", "src/gone.py", "src/logo.bin", "src/new é.py", "src/run.sh"])
        self.assertEqual(data["diff_scan"]["size"]["files"], 5)

    def test_files_that_the_reader_does_not_find_stop_the_scan(self):
        repo = make_repo(self.tmp / "repo", change={"src/one.py": "x = 1\n", "src/two.py": "x = 2\n"})
        self.assertEqual(self.scan("--repo", repo)["scope_check"]["files"], 2)
        real = subprocess.run(["sh", "-c", "command -v git"], check=True, capture_output=True, text=True).stdout.strip()
        # A git that prints a changed diff but answers every other command. "$*" holds the arguments.
        for label, diff, missing in (("none", ":", ["src/one.py", "src/two.py"]),
                                     ("one lost", f'"{real}" "$@" -- src/one.py', ["src/two.py"])):
            with self.subTest(label):
                shim = self.tmp / label
                shim.mkdir()
                (shim / "git").write_text(f'#!/bin/sh\ncase "$*" in\n*--name-only*) exec "{real}" "$@" ;;\n'
                                          f'*" diff "*) {diff} ;;\n*) exec "{real}" "$@" ;;\nesac\n')
                (shim / "git").chmod(0o755)
                res = self.run_scan("--repo", repo, env={"PATH": f"{shim}{os.pathsep}{ENV['PATH']}"})
                self.assert_fails(res, *missing)
                self.assertEqual("src/one.py" in res.stderr.decode(), "src/one.py" in missing)


class DiffFileTests(ScanTestCase):
    """--diff reads a saved or pasted diff in place of the Git range."""

    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "repo", change={"src/app.py": SWALLOW, "src/é.py": "class JobFactory:\n    pass\n"})
        self.diff = git(self.repo, "diff", "main...HEAD")

    def test_file_and_stdin_match_the_git_range(self):
        path = self.tmp / "pr.diff"
        path.write_bytes(self.diff)
        want = self.scan("--repo", self.repo)
        got = self.scan("--repo", self.repo, "--diff", path)
        self.assertEqual(self.scan("--repo", self.repo, "--diff", "-", stdin=self.diff), got)
        self.assertEqual(got["adr_match"], want["adr_match"])
        self.assertEqual(got["scope_check"]["areas"], want["scope_check"]["areas"])
        self.assertEqual(got["diff_scan"], want["diff_scan"])

    def test_history_of_the_repo_is_read(self):
        for i in range(1, 5):
            write(self.repo, {"src/app.py": f"a = {i}\n", "src/pair.py": f"b = {i}\n"})
            commit(self.repo, f"together {i}")
        data = self.scan("--repo", self.repo, "--diff", "-", stdin=self.diff)["diff_scan"]
        self.assertEqual(data["hotspots"][0], {"file": "src/app.py", "commits": 6})
        self.assertEqual([m["usually_changes_with"] for m in data["cochange_missing"]], ["src/pair.py"])
        self.assertNotIn("skipped", data)

    def test_history_checks_are_named_as_skipped(self):
        plain, new = self.tmp / "no git", self.tmp / "no commits"
        for folder in (plain, new):
            write(folder, {"src/a.py": "x = JobFactory()\n"})
        git(new, "init")
        unpacked = self.repo / "unpacked"  # a folder that the repository around it does not track
        write(unpacked, {"src/a.py": "x = JobFactory()\n"})
        for args, reason in (((), "no --repo given"), (("--repo", plain), "Git can't open a repository"), (("--repo", new), "no commits"),
                             (("--repo", unpacked), "tracks no file")):
            with self.subTest(reason):
                data = self.scan(*args, "--diff", "-", stdin=self.diff)["diff_scan"]
                self.assertNotIn("hotspots", data)
                self.assertNotIn("cochange_missing", data)
                for name in ("hotspots", "cochange_missing"):
                    self.assertIn(reason, data["skipped"][name])
                self.assertEqual("repo_references" in data["skipped"], not args)
                self.assertRegex(self.text(*args, "--diff", "-", stdin=self.diff), rf"(?m)^Skipped: .*hotspots.*{reason}")

    def test_history_without_a_work_tree_is_read(self):
        for option in ("--bare", "--no-checkout"):
            with self.subTest(option):
                clone = self.tmp / option
                git(self.repo, "clone", option, str(self.repo), str(clone))
                got = self.scan("--repo", clone, "--diff", "-", stdin=self.diff)["diff_scan"]
                self.assertNotIn("hotspots", got.get("skipped", {}))

    def test_without_repo_no_tree_is_searched_for_references(self):
        data = self.scan("--diff", "-", stdin=self.diff)
        self.assertIn("repo_references", data["diff_scan"]["skipped"])
        self.assertNotIn("repo_references", data["diff_scan"]["signals"]["abstraction"][0])

    def test_without_repo_no_adr_of_the_current_folder_is_read(self):
        write(self.repo, {"docs/directives/code.md": "---\nsources: [src/**]\n---\n# Rules\n\n- Keep it small. [judgment]\n"})
        def files(*args):
            out = self.scan("--diff", "-", *args, stdin=self.diff, cwd=self.repo)["adr_match"]
            return [m["file"] for m in out["matching"]], [k for k in out if k.startswith("skipped")]
        self.assertEqual(files(), ([], ["skipped"]))
        self.assertRegex(self.text("--diff", "-", stdin=self.diff, cwd=self.repo), r"== adr_match\nSkipped: .*no --repo given")
        self.assertEqual(files("--adr-dir", "docs/adr"), (["docs/adr/0001-demo.md"], []))
        self.assertEqual(files("--rules-dir", "docs/directives"), (["docs/directives/code.md"], ["skipped_adr_folders"]))
        self.assertIn("no --repo given", self.text("--diff", "-", "--rules-dir", "docs/directives", stdin=self.diff, cwd=self.repo).split("== adr_match")[1])
        self.assertEqual(files("--repo", "."), (["docs/adr/0001-demo.md"], []))
        self.assertEqual(len(self.scan("--base", "main", cwd=self.repo)["adr_match"]["matching"]), 1)

    def test_branch_of_the_checkout_is_not_used(self):
        self.assertEqual(self.scan("--repo", self.repo, "--diff", "-", stdin=self.diff)["scope_check"]["linked_issues"], [])
        given = self.scan("--repo", self.repo, "--diff", "-", "--branch", "fix/7-x", stdin=self.diff)
        self.assertEqual(given["scope_check"]["linked_issues"], ["#7"])

    def test_diff_and_base_exclude_each_other(self):
        self.assertEqual(self.run_scan("--diff", "-", "--base", "main", stdin=self.diff).returncode, 2)

    def test_input_that_is_not_a_diff_is_an_error(self):
        for label, data in (("prose", b"see the PR\n"), ("colored", b"\x1b[1mdiff --git a/x b/x\x1b[m\n"), ("blank", b"\n"),
                            ("plain diff -u", b"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")):
            with self.subTest(label):
                self.assert_fails(self.run_scan("--diff", "-", stdin=data), "--diff")
        for name in (self.tmp / "missing.diff", ""):
            self.assert_fails(self.run_scan("--diff", name), "--diff")

    def test_empty_input_is_an_empty_change(self):
        data = self.scan("--diff", "-")
        self.assertEqual(data["scope_check"]["files"], 0)
        self.assertEqual(len(data["diff_scan"]["unread"]), 1)
        self.assertRegex(self.text("--diff", "-"), r"(?m)^Not read: .*--diff.*empty")

    def test_other_forms_of_the_same_diff(self):
        want = self.scan("--diff", "-", stdin=self.diff)
        forms = {
            "no prefix": git(self.repo, "diff", "--no-prefix", "main...HEAD"),
            "other prefix": git(self.repo, "diff", "--src-prefix=i/", "--dst-prefix=w/", "main...HEAD"),
            "CRLF": self.diff.replace(b"\n", b"\r\n"),
            "byte order mark": b"\xef\xbb\xbf" + self.diff,
            "no last newline": self.diff.rstrip(b"\n"),
            "code fence": b"```diff\n" + self.diff + b"```\n",
            "mail patch": git(self.repo, "format-patch", "--stdout", "main"),
        }
        for label, data in forms.items():
            with self.subTest(label):
                self.assertEqual(self.scan("--diff", "-", stdin=data), want)

    def test_blank_context_line_without_its_space(self):
        data = b"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,4 @@\n a\n\n+b  # noqa\n c\n"
        got = self.scan("--diff", "-", stdin=data)["diff_scan"]
        self.assertEqual([s["line"] for s in got["signals"]["suppress"]], [3])
        self.assertNotIn("unread", got)

    def test_damaged_hunks_are_reported(self):
        head = b"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        good = b"diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -0,0 +1 @@\n+y = 1  # noqa\n"
        for label, hunk in (("cut short", b"@@ -1,2 +1,9 @@\n a\n+b\n"), ("too long", b"@@ -1 +1,2 @@\n a\n+b\n+c\n"),
                            ("wrong side", b"@@ -1 +1,3 @@\n a\n-b\n+c\n+d\n")):
            with self.subTest(label):
                got = self.scan("--diff", "-", stdin=head + hunk + good)["diff_scan"]
                self.assertEqual(len(got["unread"]), 1)
                self.assertEqual([s["file"] for s in got["signals"]["suppress"]], ["y.py"])
                self.assertRegex(self.text("--diff", "-", stdin=head + hunk + good), r"(?m)^Not read: .*line 4")

    def unread(self, data):
        return self.scan("--diff", "-", stdin=data)["diff_scan"].get("unread", [])

    def test_lost_or_cut_hunk_header_is_reported(self):
        head = b"diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n"
        good = b"diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -0,0 +1 @@\n+y = 1  # noqa\n"
        first = b"@@ -1 +1,2 @@\n a\n+b\n"
        for label, body, line in (("lost", b" a\n+b\n", 4), ("cut", b"@@ -1 +1,\n a\n+b\n", 4), ("lost, content like a header", b"--- note\n", 4),
                                  ("lost with the names", None, 2), ("nothing left", b"", 4),
                                  ("second one cut", first + b"@@ -9 +10\n-c\n", 7)):
            with self.subTest(label):
                data = (head[:head.index(b"---")] + b" a\n+b\n" if body is None else head + body) + good
                got = self.scan("--diff", "-", stdin=data)["diff_scan"]
                self.assertEqual(len(got["unread"]), 1)
                self.assertRegex(got["unread"][0], rf"line {line}\b")
                self.assertEqual([s["file"] for s in got["signals"]["suppress"]], ["y.py"])
        self.assertEqual(len(self.unread(head)), 1)  # cut off at the end of the input

    def test_hunk_without_its_file_line_is_reported(self):
        whole = b"diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n a\n+b\n"
        orphan = b"@@ -1 +1,2 @@\n a\n+c  # noqa\n@@ -9 +10,2 @@\n d\n+e\n"
        names = b"--- a/y.py\n+++ b/y.py\n"
        for label, data in (("first file", orphan + whole), ("later file", whole + names + orphan),
                            ("later file with its index line", whole + b"index 3..4 100644\n" + names + orphan)):
            with self.subTest(label):
                got = self.scan("--diff", "-", stdin=data)["diff_scan"]
                self.assertEqual((got["size"]["files"], got["size"]["added"]), (1, 1))
                self.assertNotIn("suppress", got["signals"])
                start = data.find(b"index 3..4") if b"index 3..4" in data else data.index(orphan)
                line = data[:start].count(b"\n") + 1
                self.assertRegex(" ".join(got["unread"]), rf"line {line}\b")

    def test_lost_file_line_next_to_a_file_without_hunks_is_reported(self):
        renamed = b"diff --git a/o.py b/n.py\nsimilarity index 100%\nrename from o.py\nrename to n.py\n"
        mode = b"old mode 100644\nnew mode 100755\n"
        gone = b"deleted file mode 100644\nindex 1..0\n--- a/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x  # noqa\n"
        hunk = b"diff --git a/h.py b/h.py\nindex 1..2 100644\n--- a/h.py\n+++ b/h.py\n@@ -1 +1 @@\n-a\n+b\n"
        for label, before, lost, after in (("deleted after a rename", renamed, gone, b""), ("rename after a rename", renamed, renamed[25:], b""),
                                           ("mode after a hunk", hunk, mode, b""), ("mode first", b"", mode, hunk)):
            with self.subTest(label):
                line = before.count(b"\n") + 1
                got = self.scan("--diff", "-", stdin=before + lost + after)
                self.assertEqual(len(got["diff_scan"]["unread"]), 1)
                self.assertRegex(got["diff_scan"]["unread"][0], rf"line {line}\b")
                self.assertEqual(self.code_paths(got), ["h.py" if hunk in (before, after) else "n.py"])
                self.assertEqual(got["diff_scan"]["size"]["removed"], int(hunk in (before, after)))

    def test_cut_file_header_is_reported(self):
        good = b"diff --git a/y.py b/y.py\nindex 1..2 100644\n--- a/y.py\n+++ b/y.py\n@@ -1 +1,2 @@\n y\n+z\n"
        names = b"diff --git a/x.py b/x.py\n"
        for label, head in (("file line", names), ("old name", names + b"index 1..2 100644\n--- a/x.py\n"),
                            ("index", names + b"index 1..2 100644\n"), ("new file", names + b"new file mode 100644\n"),
                            ("deleted file", names + b"deleted file mode 100644\n"), ("old mode", names + b"old mode 100644\n"),
                            ("rename", names + b"similarity index 90%\nrename from w.py\n")):
            for after in (b"", good):
                with self.subTest(label, last=not after):
                    unread = self.unread(head + after)
                    self.assertEqual(len(unread), 1)
                    self.assertRegex(unread[0], rf"line {len(head.splitlines())}\b")

        with self.subTest("the rest of one file and the start of the next one"):
            unread = self.unread(names + b"index 1..2 100644\n--- a/x.py\n" + b"".join(good.splitlines(True)[2:]))
            self.assertRegex(" ".join(unread), r"line 3\b")

    def test_hunk_of_a_lost_file_is_reported(self):
        first = b"diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n a\n+b\n@@ -9 +10,2 @@\n c\n+d\n"
        for label, hunk in (("changed file", b"@@ -3 +3,2 @@\n e\n+f\n"), ("new file", b"@@ -0,0 +1 @@\n+f\n"),
                            ("deleted file", b"@@ -1 +0,0 @@\n-f\n")):
            with self.subTest(label):
                got = self.scan("--diff", "-", stdin=first + hunk)["diff_scan"]
                self.assertEqual((got["size"]["added"], got["size"]["removed"]), (2, 0))
                self.assertRegex(" ".join(got["unread"]), r"line 11\b")

    def test_hunk_that_only_looks_repeated_is_reported(self):
        first = b"diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n d\n"
        for label, hunk in (("other text", b"@@ -2,3 +2,3 @@\n x\n y\n-p\n+q\n"), ("an added line", b"@@ -3 +2,3 @@\n+c\n d\n+q\n"),
                            ("the old side starts again", b"@@ -1 +4,2 @@\n e\n+f\n")):
            with self.subTest(label):
                got = self.scan("--diff", "-", stdin=first + hunk)["diff_scan"]
                self.assertEqual((got["size"]["added"], got["size"]["removed"]), (1, 1))
                self.assertRegex(" ".join(got["unread"]), r"line 10\b")

    def test_real_git_output_of_special_options_is_read(self):
        code = [f"{line}\n" for i in range(3) for line in (f"# note {i}", f"def f{i}():", f"    a{i}()", f"    b{i}()", f"    c{i}()")]
        text = [f"line {i}\n" for i in range(60)]
        body = "def f():\n    # why\n    -- q\n    x = 1\n# c\n# a\ndef f():\n"
        middle = "class H:\n    a()\n    b()\n    pass\n# a\nx = 1\n"
        repo = make_repo(self.tmp / "special", base={
            "start.py": f"# b\n# c\n{middle}    pass\n    pass\n\n    pass\nclass H:\n\n    # why\n    x = 1\n    b()\n    # why\n",
            "f.py": "".join(code[1:]), "old.txt": "".join(text), "big.txt": "".join(text),
            "blank.py": "# a\n" + body + "\n    a()\n    if x:\n# a\n# c\ndef f():\n"})
        git(repo, "mv", "old.txt", "new.txt")
        write(repo, {"start.py": f"# c\n{middle}\n    pass\n    pass\n    pass\nclass H:\n    # why\n    x = 1\n    b()\n",
                     "f.py": "".join(line for line in code[1:] if line not in ("    c0()\n", "    b2()\n")),
                     "new.txt": "".join(text[:-1]) + "line  59\n\n", "big.txt": "".join(f"other {i}\n" for i in range(60)),
                     "blank.py": body + "    a()\n\n    if x:\n# a\n# c\n"})
        git(repo, "commit", "-a", "-m", "change")
        renamed = ["old.txt", "new.txt"]
        for args, names, size in ((["-W"], ["f.py"], (0, 2)), (["-W", "--ignore-blank-lines"], ["blank.py"], (1, 2)),
                                  (["-W", "--ignore-blank-lines"], ["start.py"], (0, 4)),
                                  (["-w", "--ignore-blank-lines", "-M"], renamed, (0, 0)),
                                  (["-I^", "-M"], renamed, (0, 0)), (["-B", "-D"], ["big.txt"], (60, 0))):
            with self.subTest(" ".join(args)):
                got = self.scan("--diff", "-", stdin=git(repo, "diff", *args, "main...HEAD", "--", *names))["diff_scan"]
                self.assertEqual((got["size"]["added"], got["size"]["removed"]), size)
                self.assertNotIn("unread", got)

    def test_real_git_output_has_no_unread_part(self):
        text = "a\nb\nc\n"
        repo = make_repo(self.tmp / "forms", base={"old.py": text, "run.sh": "x\n", "gone.py": "x\n", "z.py": text},
                         change={"old.py": None, "new.py": text, "gone.py": None, "logo.bin": bytes(range(256)), "empty.py": ""})
        quoted = "quote a hunk\n\n--- a/z.py\n+++ b/z.py\n@@ -1 +1,2 @@\n a\n+b\n@@ cut\n\n- a list\n"
        git(repo, "update-index", "--chmod=+x", "run.sh")
        git(repo, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",vendored")
        git(repo, "commit", "-m", quoted)
        git(repo, "update-index", "--cacheinfo", "160000," + "2" * 40 + ",vendored")
        git(repo, "commit", "-m", quoted)
        write(repo, {"run.sh": "y\n", "z.py": "a\nb"})
        git(repo, "commit", "-a", "-m", quoted)
        for args in (["diff", "main...HEAD"], ["diff", "--binary", "main...HEAD"], ["diff", "--submodule=log", "main...HEAD"],
                     ["diff", "--submodule=diff", "main...HEAD"], ["diff", "-U0", "main...HEAD"], ["diff", "--patch-with-stat", "main...HEAD"],
                     ["log", "-p", "main..HEAD"], ["format-patch", "--stdout", "main"], ["format-patch", "--stdout", "--no-signature", "main"],
                     ["format-patch", "--stdout", "--signature=- me\n+ you", "main"], ["format-patch", "--stdout", "--attach", "main"],
                     ["format-patch", "--stdout", "--submodule=log", "--cover-letter", "main"]):
            with self.subTest(" ".join(args)):
                self.assertEqual(self.unread(git(repo, *args)), [])
        # Indented text right after a file without hunks.
        git(repo, "mv", "new.py", "moved.py")
        git(repo, "commit", "-m", quoted)
        write(repo, {"z.py": "a\n"})
        git(repo, "commit", "-a", "-m", quoted)
        for args in (["log", "-p", "--reverse", "--abbrev-commit", "main..HEAD"], ["-c", "log.abbrevCommit=true", "log", "-p", "--reverse", "main..HEAD"],
                     ["format-patch", "--stdout", "-1", "-v2", "--interdiff=HEAD~2", "HEAD~1"],
                     ["format-patch", "--stdout", "-1", "-v2", "--range-diff=HEAD~2..HEAD~1", "HEAD~1"]):
            with self.subTest(" ".join(args)):
                self.assertEqual(self.unread(git(repo, *args)), [])

    def test_message_of_the_next_patch_is_not_content(self):
        repo = make_repo(self.tmp / "series", change={"a.py": "x = 1\n"})
        write(repo, {"b.py": "y = 1\ny = 2\n"})
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "second\n\n@@ -1 +1,2 @@\n x\n+TODO in a message")
        for option in ("--signature=x", "--no-signature"):
            with self.subTest(option):
                got = self.scan("--diff", "-", stdin=git(repo, "format-patch", "--stdout", option, "main"))["diff_scan"]
                self.assertEqual((got["size"]["added"], got["signals"]), (3, {}))
        from_line = b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n From " + b"1" * 40 + b" x\n+b\n"
        got = self.scan("--diff", "-", stdin=from_line)["diff_scan"]
        self.assertEqual((got["size"]["added"], got.get("unread")), (1, None))

    def test_unknown_file_name_form_is_reported(self):
        data = git(self.repo, "diff", "--src-prefix=old/", "--dst-prefix=new/", "main...HEAD", "--", "src/app.py")
        self.assertEqual(self.scan("--diff", "-", stdin=data)["diff_scan"]["unread"], ["the file name at line 1"])

    def test_combined_diff_is_reported(self):
        merge = b"diff --cc m.py\nindex 1,2..3\n--- a/m.py\n+++ b/m.py\n@@@ -1,1 -1,1 +1,2 @@@\n  a\n++b\n"
        got = self.scan("--diff", "-", stdin=self.diff + merge)
        self.assertEqual(len(got["diff_scan"]["unread"]), 1)
        self.assertEqual(got["scope_check"]["files"], 2)


class AdrTests(ScanTestCase):
    def match(self, scope, change="src/a.py"):
        """How one ADR with this scope text is listed for a change to one file."""
        repo = make_repo(Path(tempfile.mkdtemp(dir=self.tmp)) / "repo", base={"docs/adr/0001.md": adr(scope)}, adr_rel=None,
                         change={change: "x = 1\n"})
        out = self.scan("--repo", repo)["adr_match"]
        return "match" if out["matching"] else "without scope" if out["without_scope"] else "other files"

    def test_scope_line_forms(self):
        for label in ("Scope: {}", "**Scope:** {}", "**Scope**: {}", "- **Scope:** {}", "* Scope: {}", "__Scope:__ {}", "*Scope:* {}",
                      "**Scope: {}**", "Scope: `{}`"):
            with self.subTest(label):
                self.assertEqual(self.match(label.format("billing/**")), "other files")
                self.assertEqual(self.match(label.format("src/**")), "match")
                self.assertEqual(self.match(label.format("none")), "without scope")

    def test_scope_on_the_next_line(self):
        for label in ("Scope:\n{}", "**Scope:**\n{}", "Scope:\n\n  {}", "- **Scope:**\n  {}", "Scope:\n`{}`", "Scope:\nlib/**, {}"):
            with self.subTest(label):
                self.assertEqual(self.match(label.format("src/**")), "match")
                self.assertEqual(self.match(label.format("billing/**")), "other files")
        for text in ("Scope:\nAll code in src/** and lib/**", "**Scope:**\n**Owner:** src/**", "**Scope:**\n**Owner:**", "Scope:\n***",
                     "Scope:\n\n* * *", "Scope:\nnone", "* Scope:\n* src/**", "Scope:\n## Context src/**"):
            with self.subTest(text):
                self.assertEqual(self.match(text), "without scope")

    def test_scope_that_starts_with_stars(self):
        for scope in ("Scope: **/*.sql", "**Scope:** **/*.sql", "**Scope: **/*.sql**", "Scope:**/*.sql"):
            with self.subTest(scope):
                self.assertEqual(self.match(scope, change="db/q.sql"), "match")
                self.assertEqual(self.match(scope), "other files")

    def test_scope_as_a_list(self):
        for scope in ("Scope:\n- billing/**\n- src/**", "**Scope:**\n\n* billing/**\n* `src/**`", "- Scope:\n  - billing/**\n  - src/**"):
            with self.subTest(scope):
                self.assertEqual(self.match(scope), "match")
                self.assertEqual(self.match(scope, change="web/a.py"), "other files")

    def test_scope_without_a_value(self):
        for scope in ("Scope:", "**Scope:**", "- Scope:\n- Owner: src/**"):
            with self.subTest(scope):
                self.assertEqual(self.match(scope), "without scope")

    def test_every_default_folder_is_read(self):
        folders = ("docs/adr", "docs/decisions", "doc/adr", "adr")
        for folder in folders:
            with self.subTest(folder):
                data = self.scan("--repo", make_repo(self.tmp / folder.replace("/", "-"), adr_rel=folder))
                self.assertEqual([m["file"] for m in data["adr_match"]["matching"]], [f"{folder}/0001-demo.md"])
        repo = make_repo(self.tmp / "all", base={f"{f}/0001.md": adr("Scope: src/**") for f in folders}, adr_rel=None)
        data = self.scan("--repo", repo)
        self.assertEqual({m["file"] for m in data["adr_match"]["matching"]}, {f"{f}/0001.md" for f in folders})

    def test_linked_folder_is_read_once(self):
        repo = make_repo(self.tmp / "repo")
        (repo / "adr").symlink_to("docs/adr")
        self.assertEqual(len(self.scan("--repo", repo)["adr_match"]["matching"]), 1)

    def test_rules_dir(self):
        rule = "---\nsources: [src/**]\nenforced-by: [lint]\n---\n# Rules\n\n- Keep it small. [judgment]\n- No tabs. [enforced: lint]\n"
        repo = make_repo(self.tmp / "repo", adr_rel=None, base={"docs/directives/code.md": rule})
        (got,) = self.scan("--repo", repo, "--rules-dir", "docs/directives")["adr_match"]["matching"]
        self.assertEqual((got["kind"], got["judgment_rules"]), ("rule", ["Keep it small. [judgment]"]))
        self.assertIn("(1 enforced rules omitted)", self.text("--repo", repo, "--rules-dir", "docs/directives"))


if __name__ == "__main__":
    unittest.main()
