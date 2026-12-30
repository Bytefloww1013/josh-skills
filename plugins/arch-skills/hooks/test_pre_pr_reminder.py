#!/usr/bin/env python3
"""Tests for the reminder hook, run through its launcher (Claude Code and Antigravity payloads). Standard library only."""
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

LAUNCH = Path(__file__).resolve().parent / "bin/launch.sh"
HOOKS_JSON = Path(__file__).resolve().parent / "hooks.json"
ANTIGRAVITY_HOOKS_JSON = Path(__file__).resolve().parent.parent / "hooks.json"
GIT_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")
ENV = {
    **{k: v for k, v in os.environ.items() if k not in GIT_VARIABLES},
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], env=ENV, check=True, capture_output=True, text=True)


def make_branch(root, files):
    """A repo on main with one commit, then a branch that adds `files`."""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-b", "main")
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "init")
    git(root, "checkout", "-b", "doc/add-issue1-demo")
    for name in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "change")


def invoke(payload_text, proc_cwd=None, env=None):
    out = subprocess.run(
        ["/bin/sh", str(LAUNCH)],
        input=payload_text,
        cwd=str(proc_cwd) if proc_cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def run_claude(command, cwd, env=None):
    payload = {"tool_input": {"command": command}, "cwd": str(cwd), "tool_use_id": "toolu_01"}
    return invoke(json.dumps(payload), env=env)


def run_antigravity(command, cwd=None, *, arg_key="CommandLine", workspace_paths=None, proc_cwd=None):
    payload = {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_01",
            "name": "run_command",
            "args": {arg_key: command},
        },
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    if workspace_paths is not None:
        payload["workspacePaths"] = [str(p) for p in workspace_paths]
    return invoke(json.dumps(payload), proc_cwd=proc_cwd)


class PrePrReminderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def assert_skipped(self, harness, raw):
        if harness == "claude":
            self.assertEqual(raw, "")
        else:
            parsed = json.loads(raw)
            self.assertEqual(parsed, {"decision": "allow"})

    def assert_reminded(self, harness, raw):
        parsed = json.loads(raw)
        if harness == "claude":
            hook_out = parsed.get("hookSpecificOutput") or {}
            self.assertEqual(hook_out.get("hookEventName"), "PreToolUse")
            self.assertIn("pr-erosion-check", hook_out.get("additionalContext", ""))
        else:
            self.assertEqual(parsed.get("decision"), "allow")
            self.assertIn("pr-erosion-check", parsed.get("reason", ""))

    def run_for_both(self, command, cwd):
        return (
            ("claude", run_claude(command, cwd)),
            ("antigravity", run_antigravity(command, cwd)),
        )

    def test_other_commands_get_no_reminder(self):
        for harness, raw in self.run_for_both("gh pr list", self.root):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_docs_only_branch_skips_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["GLOSSARY.md", "docs/guide.mdx", "notes.txt"])
        for harness, raw in self.run_for_both("gh pr create --base main --title t --body b", repo):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_code_change_gets_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["GLOSSARY.md", "src/app.py"])
        for harness, raw in self.run_for_both("gh pr create --title t --body b", repo):
            with self.subTest(harness=harness):
                self.assert_reminded(harness, raw)

    def test_code_renamed_to_doc_gets_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["app.py"])
        git(repo, "branch", "before-rename")
        git(repo, "mv", "app.py", "app.md")
        git(repo, "commit", "-m", "rename")
        for harness, raw in self.run_for_both("gh pr create --base before-rename", repo):
            with self.subTest(harness=harness):
                self.assert_reminded(harness, raw)

    def test_cd_in_command_picks_the_repo(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        other = self.root / "elsewhere"
        other.mkdir()
        for harness, raw in self.run_for_both(f"cd {repo} && gh pr create --base main --title t", other):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_unknown_repo_or_base_gets_reminder(self):
        for harness, raw in self.run_for_both("gh pr create --title t", self.root):
            with self.subTest(case="non-git", harness=harness):
                self.assert_reminded(harness, raw)
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        for harness, raw in self.run_for_both("gh pr create --base nope --title t", repo):
            with self.subTest(case="unknown-base", harness=harness):
                self.assert_reminded(harness, raw)

    def test_antigravity_lowercase_command_arg(self):
        docs_repo = self.root / "docs-repo"
        make_branch(docs_repo, ["docs/guide.md"])
        self.assert_skipped("antigravity", run_antigravity("gh pr create --base main", docs_repo, arg_key="command"))

        code_repo = self.root / "code-repo"
        make_branch(code_repo, ["src/main.py"])
        self.assert_reminded("antigravity", run_antigravity("gh pr create --base main", code_repo, arg_key="command"))

    def test_antigravity_workspace_paths_fallback_when_cwd_omitted(self):
        docs_repo = self.root / "ws-docs"
        make_branch(docs_repo, ["docs/guide.md"])
        other = self.root / "plugin-dir"
        other.mkdir()
        raw = run_antigravity("gh pr create --base main", cwd=None, workspace_paths=[docs_repo], proc_cwd=other)
        self.assert_skipped("antigravity", raw)

        code_repo = self.root / "ws-code"
        make_branch(code_repo, ["src/app.py"])
        raw = run_antigravity("gh pr create --base main", cwd=None, workspace_paths=[code_repo], proc_cwd=other)
        self.assert_reminded("antigravity", raw)

    def test_extra_spaces_in_the_command_still_get_the_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["src/app.py"])
        for harness, raw in self.run_for_both("gh  pr   create --base main --title t", repo):
            with self.subTest(harness=harness):
                self.assert_reminded(harness, raw)

    def test_cd_as_an_option_value_is_not_a_directory_change(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        for harness, raw in self.run_for_both("gh pr create --base main --title cd --body example", repo):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_cd_before_a_semicolon_picks_the_repo(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        other = self.root / "elsewhere"
        other.mkdir()
        for harness, raw in self.run_for_both(f"cd {repo}; gh pr create --base main --title t", other):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_unknown_default_branch_gets_reminder(self):
        # No --base and no origin/HEAD: the default branch is not known, so local `main` is not taken for it.
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        for harness, raw in self.run_for_both("gh pr create --title t", repo):
            with self.subTest(harness=harness):
                self.assert_reminded(harness, raw)

    def test_default_branch_comes_from_origin_head(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        for harness, raw in self.run_for_both("gh pr create --title t", repo):
            with self.subTest(harness=harness):
                self.assert_skipped(harness, raw)

    def test_pr_create_wrapper_gets_reminder_on_a_code_branch(self):
        repo = self.root / "repo"
        make_branch(repo, ["src/app.py"])
        for command in (
            "bash scripts/pr-create.sh --title t",
            "sh scripts/pr-create.sh --title t",
            "./scripts/pr-create.sh --title t",
            "env GH_HOST=github.com bash scripts/pr-create.sh --title t",
            "GH_TOKEN=x bash -e scripts/pr-create.sh --title t",
            f"cd {repo} && bash scripts/pr-create.sh --base main --title t",
            "git push -u origin HEAD && bash /abs/path/scripts/pr-create.sh --title t",
            "git push -u origin HEAD\nbash scripts/pr-create.sh --title t",
        ):
            for harness, raw in self.run_for_both(command, repo):
                with self.subTest(command=command, harness=harness):
                    self.assert_reminded(harness, raw)

    def test_pr_create_wrapper_on_a_docs_only_branch_skips_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        for harness, raw in self.run_for_both("bash scripts/pr-create.sh --base main --title t", repo):
            with self.subTest(case="--base", harness=harness):
                self.assert_skipped(harness, raw)
        for harness, raw in self.run_for_both("bash scripts/pr-create.sh -B main --title t", repo):
            with self.subTest(case="-B", harness=harness):
                self.assert_skipped(harness, raw)
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        for harness, raw in self.run_for_both("bash scripts/pr-create.sh --title t", repo):
            with self.subTest(case="origin/HEAD", harness=harness):
                self.assert_skipped(harness, raw)

    def test_pr_create_wrapper_with_unknown_base_gets_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        for harness, raw in self.run_for_both("bash scripts/pr-create.sh --title t", repo):
            with self.subTest(harness=harness):
                self.assert_reminded(harness, raw)

    def test_mentioning_pr_create_wrapper_as_an_argument_gets_no_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["src/app.py"])
        for command in (
            "rg pr-create.sh",
            "cat scripts/pr-create.sh",
            'git commit -m "add pr-create.sh"',
            "bash -n scripts/lint.sh scripts/pr-create.sh",
            "echo bash scripts/pr-create.sh",
            "echo x > scripts/pr-create.sh",
            "cat > scripts/pr-create.sh <<'EOF'\nexit 0\nEOF",
        ):
            for harness, raw in self.run_for_both(command, repo):
                with self.subTest(command=command, harness=harness):
                    self.assert_skipped(harness, raw)

    def test_both_forms_in_one_command_get_one_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["src/app.py"])
        command = "bash scripts/pr-create.sh --title t || gh pr create --title t"
        for harness, raw in self.run_for_both(command, repo):
            with self.subTest(harness=harness):
                self.assertEqual(len(raw.splitlines()), 1, raw)
                self.assert_reminded(harness, raw)
                self.assertEqual(raw.count("pr-erosion-check"), 1, raw)

    def test_nul_byte_in_the_folder_still_answers(self):
        payload = {"toolCall": {"args": {"CommandLine": "gh pr create", "Cwd": "\u0000"}}}
        self.assert_reminded("antigravity", invoke(json.dumps(payload)))
        payload = {"tool_input": {"command": "gh pr create"}, "cwd": "\u0000"}
        self.assert_reminded("claude", invoke(json.dumps(payload)))

    def test_a_call_for_help_gets_no_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["src/app.py"])
        api = "gh api -X POST repos/o/r/pulls -f title=t"
        for command in ("gh pr create --help", "gh pr create -h", "gh --help pr create", "gh -h pr create",
                        "gh pr --help create", "gh pr new --help", "gh pr new -h",
                        "gh pr create --dry-run -h", f"{api} --help", f"{api} -h",
                        "gh --help api -X POST repos/o/r/pulls -f title=t"):
            for harness, raw in self.run_for_both(command, repo):
                with self.subTest(command=command, harness=harness):
                    self.assert_skipped(harness, raw)
        for command in ("gh pr create --title --help", "gh pr create --body -h", "gh pr create -- --help",
                        "gh pr create $FLAGS --help", "gh pr create --help=false", "gh --help=false pr create",
                        "gh --help pr create --help=false", "gh -z --help pr create", "gh --$X --help pr create",
                        "gh --help pr create $FLAGS", f"{api} -f --help", f"{api} -- --help", f"{api} $FLAGS --help",
                        "gh --help=false api -X POST repos/o/r/pulls -f title=t",
                        "gh --$X --help api -X POST repos/o/r/pulls -f title=t"):
            for harness, raw in self.run_for_both(command, repo):
                with self.subTest(command=command, harness=harness):
                    self.assert_reminded(harness, raw)

    def test_a_pr_about_another_repo_branch_or_host_gets_reminder(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        create = "gh pr create --base main --title t"
        api = "gh api 'repos/{owner}/{repo}/pulls' -f title=t -f base=main"
        for harness, raw in self.run_for_both(create, repo):
            with self.subTest(case="own branch", harness=harness):
                self.assert_skipped(harness, raw)
        for command in (f"{create} --repo o/r", f"{create} -R o/r", f"{create} --repo=o/r", f"{create} -Ro/r",
                        "gh pr -R o/r create --base main --title t", f"GH_REPO=o/r {create}",
                        f"env GH_HOST=ghe.example.com {create}",
                        f"{create} --head code", f"{create} -H code", f"{create} --head=code",
                        "bash scripts/pr-create.sh --base main --head code",
                        f"{api} -f head=code", f"{api} --input body.json", f"{api} --hostname ghe.example.com"):
            for harness, raw in self.run_for_both(command, repo):
                with self.subTest(command=command, harness=harness):
                    self.assert_reminded(harness, raw)

    def test_a_t3_call_is_docs_only_when_it_is_about_the_folder(self):
        repo = self.root / "repo"
        make_branch(repo, ["docs/a.md"])
        git(repo, "update-ref", "refs/remotes/origin/main", "main")
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        tool = "mcp__t3-code__tool_call"
        for reminded, args in (
            (False, {"title": "t"}),
            (False, {"title": "t", "base": "main"}),
            (False, json.dumps({"title": "t", "base": "main"})),
            (True, {"title": "t", "head": "code"}),
            (True, {"title": "t", "environmentId": "vps"}),
            (True, "not-json"),
        ):
            with self.subTest(args=args):
                call = {"name": "pull_request_create", "arguments": args}
                raw = invoke(json.dumps({"tool_name": tool, "tool_input": call, "cwd": str(repo)}))
                (self.assert_reminded if reminded else self.assert_skipped)("claude", raw)

    def test_a_closed_output_still_ends_with_exit_code_0(self):
        # Claude Code takes exit code 2 for a refusal of the call.
        payload = {"tool_input": {"command": "gh pr create"}, "cwd": str(self.root)}
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            out = subprocess.run(["/bin/sh", str(LAUNCH)], input=json.dumps(payload), stdout=write_end,
                                 stderr=subprocess.PIPE, text=True)
        finally:
            os.close(write_end)
        self.assertEqual((out.returncode, out.stderr), (0, ""))

    def test_malformed_or_non_object_json_outputs_nothing(self):
        self.assertEqual(invoke("not json"), "")
        self.assertEqual(invoke("[]"), "")
        self.assertEqual(invoke("null"), "")


class AntigravityDenyOnceTest(unittest.TestCase):
    """Antigravity drops the text of an allowed call, so the first call for a commit is denied and the retry is not."""

    ALLOW = {"decision": "allow"}
    CREATE = "gh pr create --base main --title t"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "plugin-data"
        self.env = {**ENV, "PLUGIN_DATA": str(self.data)}
        self.code_repo = self.root / "code"
        make_branch(self.code_repo, ["src/app.py"])

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, name, args, cwd=None, conversation="conv-1", env=None):
        payload = {
            "hookEventName": "PreToolUse",
            "conversationId": conversation,
            "cwd": str(cwd or self.code_repo),
            "toolCall": {"id": "toolu_01", "name": name, "args": args},
        }
        return json.loads(invoke(json.dumps(payload), env=env or self.env))

    def pre_tool(self, command, cwd=None, **options):
        return self.call("run_command", {"CommandLine": command}, cwd, **options)

    def assert_denied(self, out):
        self.assertEqual(out.get("decision"), "deny", out)
        self.assertIn("pr-erosion-check", out["reason"])

    def commit(self, repo):
        git(repo, "commit", "--allow-empty", "-m", "next")

    def test_the_first_call_is_denied_and_the_retry_is_allowed(self):
        for command in (
            self.CREATE,
            "gh pr new --title t",
            "gh api -X POST repos/o/r/pulls -f title=t -f head=x -f base=main",
            "bash scripts/pr-create.sh --title t",
            "bash scripts/pr-create.sh --title t || gh pr create --title t",
        ):
            with self.subTest(command=command):
                self.commit(self.code_repo)
                self.assert_denied(self.pre_tool(command))
                self.assertEqual(self.pre_tool(command), self.ALLOW)
                self.assertEqual(self.pre_tool(command), self.ALLOW)

    def test_a_new_commit_is_denied_once_again(self):
        self.assert_denied(self.pre_tool(self.CREATE))
        self.assertEqual(self.pre_tool(self.CREATE), self.ALLOW)
        self.commit(self.code_repo)
        self.assert_denied(self.pre_tool(self.CREATE))
        self.assertEqual(self.pre_tool(self.CREATE), self.ALLOW)

    def test_each_conversation_is_denied_once(self):
        for conversation in ("conv-1", "conv-2", "a/b", "a_b", "../../escape"):
            with self.subTest(conversation=conversation):
                self.assert_denied(self.pre_tool(self.CREATE, conversation=conversation))
                self.assertEqual(self.pre_tool(self.CREATE, conversation=conversation), self.ALLOW)
        outside = [p for p in self.root.rglob("*") if p.is_file() and p.stat().st_size == 0
                   and not p.is_relative_to(self.data) and ".git" not in p.parts]
        self.assertEqual(outside, [])

    def test_t3_tools_are_denied_once(self):
        args = {"title": "t", "body": "b"}
        for name, call in (
            ("pull_request_create", args),
            ("mcp__t3-code__pull_request_create", args),
            ("tool_call", {"name": "pull_request_create", "arguments": args}),
            ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "pull_request_create", "Arguments": args}),
        ):
            with self.subTest(name=name):
                self.commit(self.code_repo)
                self.assert_denied(self.call(name, call))
                self.assertEqual(self.call(name, call), self.ALLOW)

    def test_other_t3_tools_are_allowed(self):
        text = "Then call pull_request_create or run gh pr create."
        for name, call in (
            ("mcp__t3-code__create_issue", {"title": "t", "body": text}),
            ("tool_call", {"name": "create_issue", "arguments": {"body": text}}),
            ("call_mcp_tool", {"ServerName": "t3-code", "ToolName": "pull_request_read", "Arguments": {}}),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.call(name, call), self.ALLOW)

    def test_docs_only_branch_and_mentions_are_allowed(self):
        docs_repo = self.root / "docs"
        make_branch(docs_repo, ["docs/a.md"])
        self.assertEqual(self.pre_tool(self.CREATE, docs_repo), self.ALLOW)
        self.assertEqual(self.call("pull_request_create", {"title": "t", "base": "main"}, docs_repo), self.ALLOW)
        own = "gh api 'repos/{owner}/{repo}/pulls' -f title=t -f base=main"
        self.assertEqual(self.pre_tool(own, docs_repo), self.ALLOW)
        for command in ("git status", "echo 'gh pr create'", "cat <<'EOF'\ngh pr create\nEOF"):
            self.assertEqual(self.pre_tool(command), self.ALLOW)
        self.assertFalse(self.data.exists())

    def test_a_call_with_two_repos_is_denied_until_both_are_known(self):
        other = self.root / "other"
        make_branch(other, ["src/b.py"])
        self.assert_denied(self.pre_tool(self.CREATE))
        both = f"{self.CREATE}; cd {other} && {self.CREATE}"
        self.assert_denied(self.pre_tool(both))
        self.assertEqual(self.pre_tool(both), self.ALLOW)

    def test_a_docs_only_repo_beside_a_known_one_is_not_counted(self):
        docs_repo = self.root / "docs"
        make_branch(docs_repo, ["docs/a.md"])
        self.assert_denied(self.pre_tool(self.CREATE))
        both = f"{self.CREATE}; cd {shlex.quote(str(docs_repo))} && {self.CREATE}"
        self.assertEqual(self.pre_tool(both), self.ALLOW)
        # The documents repo has no record, so code on the same commit range is still denied.
        self.assert_denied(self.pre_tool("gh pr create --head code", docs_repo))

    def test_a_call_for_help_leaves_the_denial_for_the_real_call(self):
        self.assertEqual(self.pre_tool("gh pr create --help"), self.ALLOW)
        self.assert_denied(self.pre_tool(self.CREATE))

    def test_without_a_commit_the_call_is_still_denied_only_once(self):
        folder = self.root / "no-repo"
        folder.mkdir()
        for command, cwd in ((self.CREATE, folder), (f"cd $REPO && {self.CREATE}", self.code_repo)):
            with self.subTest(command=command):
                self.assert_denied(self.pre_tool(command, cwd))
                self.assertEqual(self.pre_tool(command, cwd), self.ALLOW)

    def test_records_older_than_a_day_are_dropped(self):
        self.assert_denied(self.pre_tool(self.CREATE))
        kept = [p for p in self.data.rglob("*") if p.is_file()]
        self.assertEqual(len(kept), 1)
        two_days_ago = time.time() - 2 * 24 * 3600
        os.utime(kept[0], (two_days_ago, two_days_ago))
        self.assert_denied(self.pre_tool(self.CREATE, conversation="new"))
        self.assertFalse(kept[0].exists())
        self.assert_denied(self.pre_tool(self.CREATE))

    def test_without_plugin_data_the_temp_folder_is_used(self):
        tmpdir = self.root / "tmp"
        tmpdir.mkdir()
        env = {k: v for k, v in self.env.items() if k != "PLUGIN_DATA"}
        env["TMPDIR"] = str(tmpdir)
        self.assert_denied(self.pre_tool(self.CREATE, env=env))
        self.assertTrue(any(p.is_file() for p in tmpdir.rglob("*")))
        self.assertEqual(self.pre_tool(self.CREATE, env=env), self.ALLOW)

    def test_a_call_that_cannot_be_recorded_is_never_denied(self):
        blocked = self.root / "not-a-folder"
        blocked.write_text("x", encoding="utf-8")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(elsewhere)
        for options in ({"env": {**self.env, "PLUGIN_DATA": str(blocked)}},
                        {"env": {**self.env, "PLUGIN_DATA": str(linked)}}, {"conversation": None}):
            with self.subTest(options=list(options)):
                out = self.pre_tool(self.CREATE, **options)
                self.assertEqual(out.get("decision"), "allow")
                self.assertIn("pr-erosion-check", out.get("reason", ""))

    def test_a_record_folder_that_others_can_write_to_is_not_used(self):
        tmpdir = self.root / "tmp"
        fallback = tmpdir / f"arch-skills-{os.getuid()}"
        temp_env = {k: v for k, v in self.env.items() if k != "PLUGIN_DATA"} | {"TMPDIR": str(tmpdir)}
        for folder, mode, env, kept in (
            (self.data, 0o755, self.env, True),
            (self.data, 0o775, self.env, True),
            (self.data / "pr-reminders", 0o755, self.env, True),
            (self.data / "pr-reminders", 0o775, self.env, False),
            (self.data / "pr-reminders", 0o777, self.env, False),
            (fallback, 0o755, temp_env, True),
            (fallback, 0o770, temp_env, False),
            (fallback, 0o777, temp_env, False),
        ):
            with self.subTest(folder=folder.name, mode=oct(mode)):
                self.commit(self.code_repo)
                folder.mkdir(parents=True, exist_ok=True)
                folder.chmod(mode)
                out = self.pre_tool(self.CREATE, env=env)
                if kept:
                    self.assert_denied(out)
                else:
                    self.assertEqual(out["decision"], "allow")
                    self.assertIn("pr-erosion-check", out["reason"])

    def test_no_model_call_gets_a_late_reminder(self):
        self.assert_denied(self.pre_tool(self.CREATE))
        payload = {"hookEventName": "PreInvocation", "conversationId": "conv-1", "invocationNum": 1}
        self.assertEqual(invoke(json.dumps(payload), env=self.env), "")


class GitEnvironmentTest(unittest.TestCase):
    """Git sets GIT_DIR and others for its own hooks. They must not point the check at another repository (#217)."""

    def test_the_folder_decides_and_not_the_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs, code = Path(tmp) / "docs-repo", Path(tmp) / "code-repo"
            make_branch(docs, ["docs/a.md"])
            make_branch(code, ["src/app.py"])
            for repo, other, reminded in ((docs, code, False), (code, docs, True)):
                env = {**ENV, "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                       "GIT_INDEX_FILE": str(other / ".git/index"), "GIT_COMMON_DIR": str(other / ".git"),
                       "GIT_OBJECT_DIRECTORY": str(other / ".git/objects")}
                subfolder = next(p for p in repo.iterdir() if p.is_dir() and p.name != ".git")
                raw = run_claude("gh pr create --base main", subfolder, env=env)
                self.assertEqual("pr-erosion-check" in raw, reminded, repo.name)

    def test_the_linked_worktree_decides_and_not_the_variables(self):
        """The main worktree and the repository of the variables both hold the kind of change with the other answer."""
        with tempfile.TemporaryDirectory() as tmp:
            for name, changed, elsewhere, reminded in (("docs", "docs/a.md", "src/app.py", False),
                                                       ("code", "src/app.py", "docs/a.md", True)):
                repo, linked, other = (Path(tmp) / f"{name}-{kind}" for kind in ("repo", "linked", "other"))
                make_branch(repo, [elsewhere])
                make_branch(other, [elsewhere])
                git(repo, "worktree", "add", "-q", "-b", "linked", str(linked), "main")
                (linked / changed).parent.mkdir()
                (linked / changed).write_text("x\n", encoding="utf-8")
                git(linked, "add", ".")
                git(linked, "commit", "-m", "change")
                values = (other / ".git", other, other / ".git/index", other / ".git", other / ".git/objects")
                together = {key: str(value) for key, value in zip(GIT_VARIABLES, values, strict=True)}
                for variables in (*({key: value} for key, value in together.items()), together):
                    with self.subTest(change=name, variables=list(variables)):
                        raw = run_claude("gh pr create --base main", (linked / changed).parent, env={**ENV, **variables})
                        self.assertEqual("pr-erosion-check" in raw, reminded)


def make_two_bases(root):
    """A repo whose branch `topic` changes code against `main` and only docs against `same-code`."""
    root.mkdir(parents=True)
    git(root, "init", "-b", "main")
    git(root, "commit", "--allow-empty", "-m", "base")
    git(root, "checkout", "-b", "topic")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "code")
    git(root, "branch", "same-code")
    (root / "notes.md").write_text("Docs.\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "docs")


class CommandSplitTest(unittest.TestCase):
    """The wrapper is found only as a command word, with operators told apart from quoted words, and each PR takes its
    base and `cd` from its own invocation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        make_two_bases(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, command, reminded, cwd=None):
        run = PrePrReminderTest.run_for_both
        for harness, raw in run(self, command, cwd or self.repo):
            with self.subTest(command=command, harness=harness):
                if reminded:
                    PrePrReminderTest.assert_reminded(self, harness, raw)
                else:
                    PrePrReminderTest.assert_skipped(self, harness, raw)

    def test_quoted_operator_is_an_argument(self):
        self.check("printf '%s\\n' '|' scripts/pr-create.sh", False)

    def test_shell_command_string_is_not_a_wrapper_run(self):
        self.check("bash -c 'echo scripts/pr-create.sh'", False)
        self.check("sh -ec 'echo scripts/pr-create.sh'", False)
        self.check("bash -s scripts/pr-create.sh < /dev/null", False)

    def test_env_option_values_are_skipped(self):
        self.check("env -u UNUSED bash scripts/pr-create.sh", True)
        self.check("env -C . -u UNUSED GH_HOST=x bash scripts/pr-create.sh", True)
        self.check("env --unset=UNUSED -- bash scripts/pr-create.sh", True)
        self.check("bash -o pipefail scripts/pr-create.sh", True)
        self.check("/usr/bin/env -u UNUSED /bin/bash scripts/pr-create.sh", True)
        self.check("env -a name bash scripts/pr-create.sh", True)
        self.check("env --file=.env bash scripts/pr-create.sh", True)
        self.check("env -f .env bash scripts/pr-create.sh", True)
        self.check("bash -eo pipefail --norc scripts/pr-create.sh", True)

    def test_wrapper_after_a_comment_line(self):
        self.check("true # comment\nbash scripts/pr-create.sh", True)
        self.check("# open the PR\nbash scripts/pr-create.sh", True)
        self.check("echo hi # bash scripts/pr-create.sh", False)

    def test_line_continuation_joins_the_wrapper_word(self):
        self.check("bash scripts/pr-create.sh\\\n --title t", True)
        self.check("bash scripts/pr-create.sh \\\n --base same-code", False)

    def test_heredoc_body_is_not_a_command(self):
        self.check("cat > notes.txt <<'EOF'\nbash scripts/pr-create.sh\nEOF\necho done", False)
        self.check("cat > notes.txt <<EOF\nhi\nEOF\nbash scripts/pr-create.sh", True)

    def test_base_of_another_subcommand_is_not_the_wrappers(self):
        self.check("bash scripts/pr-create.sh --base main; printf '%s\\n' --base same-code", True)
        self.check("bash scripts/pr-create.sh --base same-code", False)
        self.check("bash scripts/pr-create.sh --base=same-code", False)
        self.check("bash scripts/pr-create.sh -B same-code; echo --base main", False)

    def test_every_pr_must_be_docs_only_to_skip(self):
        self.check("bash scripts/pr-create.sh --base main; gh pr create --base same-code", True)
        self.check("gh pr create --base main || bash scripts/pr-create.sh --base same-code", True)
        self.check("bash scripts/pr-create.sh --base same-code || gh pr create --base same-code", False)

    def test_unknown_base_or_repo_reminds(self):
        self.check("bash scripts/pr-create.sh --base $BASE", True)
        self.check("bash scripts/pr-create.sh --base", True)
        self.check("cd $REPO && bash scripts/pr-create.sh --base same-code", True)
        self.check("bash -c 'gh pr create --base $BASE'", True)

    def test_option_values_are_not_base_flags(self):
        self.check("bash scripts/pr-create.sh --base main --body '--base=same-code'", True)
        self.check("bash scripts/pr-create.sh --base main -b --base=same-code", True)
        self.check("gh pr create --base main --title -B --body-file=x -t '-Bsame-code'", True)
        self.check("bash scripts/pr-create.sh --title t --base same-code", False)
        self.check("bash scripts/pr-create.sh -dB same-code", False)
        self.check("bash scripts/pr-create.sh -B=same-code --body=--base=main", False)

    def test_a_pr_in_a_command_string_has_its_own_base(self):
        self.check("bash -c 'gh pr create --base same-code'", False)
        self.check("bash -c 'gh pr create --base main'", True)
        self.check("gh pr create --base same-code; bash -c 'gh pr create --base main'", True)
        self.check("bash scripts/pr-create.sh --base same-code; timeout 9 sh -c 'scripts/pr-create.sh --base main'", True)

    def test_mentions_and_unreadable_commands_get_no_reminder(self):
        for command in ("echo 'gh pr create'", 'rg "gh pr new" docs', "git commit -m 'gh pr create'",
                        "cat > n.md <<'EOF'\ngh pr create\nEOF", "cat <<EOF\ngh api -X POST repos/o/r/pulls\nEOF",
                        'bash -c "$SCRIPT"', "gh pr create --title 'open", "gh pr create --dry-run",
                        "gh api repos/o/r/pulls", "gh api -X GET repos/o/r/pulls -f state=open"):
            self.check(command, False)
        # The same words as a command, beside a mention.
        for command in ("echo 'gh pr create'; gh pr new", "cat <<'EOF' && gh pr create\nx\nEOF", "gh pr new --title t",
                        "gh api -X POST repos/o/r/pulls -f title=t", 'gh api "repos/$REPO/pulls" -f title=t',
                        "timeout 60 gh pr create", "exec bash scripts/pr-create.sh", "$(scripts/pr-create.sh)"):
            self.check(command, True)

    def test_env_chdir_picks_the_repo(self):
        docs, code = self.root / "docs", self.root / "code"
        make_branch(docs, ["docs/a.md"])
        make_branch(code, ["src/app.py"])
        self.check("bash scripts/pr-create.sh --base main", False, cwd=docs)
        for start, other, reminded in ((docs, code, True), (code, docs, False)):
            for form in (f"-C {other}", f"-C{other}", f"--chdir {other}", f"--chdir={other}"):
                self.check(f"env {form} bash scripts/pr-create.sh --base main", reminded, cwd=start)
                self.check(f"env {form} gh pr create --base main", reminded, cwd=start)

    def test_a_shortened_env_option_is_a_known_gap(self):
        # The shared shell reader takes `--ch` for an unknown option, so it can't tell where the command starts.
        self.check("env --ch /tmp gh pr create", False)

    def test_pr_text_in_a_found_commands_arguments_is_not_a_pr(self):
        docs = self.root / "docs"
        make_branch(docs, ["docs/a.md"])
        self.check("bash scripts/pr-create.sh --base main --title 'Document gh pr create'", False, cwd=docs)
        self.check("gh pr create --base main --body 'run gh pr create'", False, cwd=docs)
        self.check("bash scripts/pr-create.sh --base main --body \"$(gh pr create)\"", True, cwd=docs)

    def test_cd_applies_to_later_commands_in_the_same_shell(self):
        other = self.root / "elsewhere"
        other.mkdir()
        self.check(f"cd {self.repo} && bash scripts/pr-create.sh --base same-code", False, cwd=other)
        self.check(f"(cd {self.repo}); bash scripts/pr-create.sh --base same-code", True, cwd=other)
        self.check(f"(cd {self.repo}) && (bash scripts/pr-create.sh --base same-code)", True, cwd=other)
        self.check(f"(cd {self.repo} && bash scripts/pr-create.sh --base same-code)", False, cwd=other)


class FailOpenTest(unittest.TestCase):
    PAYLOAD = json.dumps({"tool_input": {"command": "gh pr create"}, "cwd": "/"})

    def test_without_git_the_reminder_still_comes(self):
        self.assertIn("pr-erosion-check", invoke(self.PAYLOAD, env={"PATH": "/nonexistent"}))

    def test_without_a_program_the_launcher_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            launch = Path(tmp) / "launch.sh"
            launch.write_bytes(LAUNCH.read_bytes())
            out = subprocess.run(["/bin/sh", str(launch)], input=self.PAYLOAD,
                                 env={"PATH": "/nonexistent"}, capture_output=True, text=True)
            self.assertEqual((out.returncode, out.stdout, out.stderr), (0, "", ""))

    def test_the_launcher_finds_the_program_with_an_empty_path_and_through_a_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link.sh"
            link.symlink_to(LAUNCH)
            for path in ("", "/nonexistent"):
                out = subprocess.run(["/bin/sh", str(link)], input=self.PAYLOAD, env={"PATH": path},
                                     capture_output=True, text=True)
                self.assertIn("pr-erosion-check", out.stdout, out.stderr)


class HooksConfigTest(unittest.TestCase):
    """The registrations send every tool that can open a PR to the hook, which then reads the call itself. A narrower
    rule on the command would miss `gh pr new`, `gh api` and wrapped commands."""

    def only_group(self, path, plugin_key):
        events = json.loads(path.read_text(encoding="utf-8"))[plugin_key]
        self.assertEqual(list(events), ["PreToolUse"])
        (group,) = events["PreToolUse"]
        (handler,) = group["hooks"]  # one handler gives one reminder
        self.assertNotIn("if", handler)
        self.assertIn("hooks/bin/launch.sh", handler["command"])
        return group["matcher"]

    def test_claude_code_runs_the_hook_for_bash_and_the_t3_tools(self):
        self.assertEqual(set(self.only_group(HOOKS_JSON, "hooks").split("|")),
                         {"Bash", "mcp__t3-code__pull_request_create", "mcp__t3-code__tool_call"})

    def test_antigravity_runs_the_hook_for_commands_and_mcp_tools(self):
        matcher = self.only_group(ANTIGRAVITY_HOOKS_JSON, "arch-skills")
        for tool in ("run_command", "call_mcp_tool", "mcp_tool", "pull_request_create", "tool_call",
                     "mcp__t3-code__pull_request_create", "mcp_t3-code_tool_call"):
            self.assertTrue(re.fullmatch(matcher, tool), tool)
        for tool in ("view_file", "write_to_file", "pull_request_read"):
            self.assertFalse(re.fullmatch(matcher, tool), tool)


if __name__ == "__main__":
    unittest.main()
