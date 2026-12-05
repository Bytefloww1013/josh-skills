#!/usr/bin/env python3
"""Tests for pre_pr_reminder.py (Claude Code and Antigravity payloads). Standard library only."""
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "pre_pr_reminder.py"
HOOKS_JSON = Path(__file__).resolve().parent / "hooks.json"
ANTIGRAVITY_HOOKS_JSON = Path(__file__).resolve().parent.parent / "hooks.json"
ENV = {
    **os.environ,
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


def invoke(payload_text, proc_cwd=None, env=None, args=()):
    out = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=payload_text,
        cwd=str(proc_cwd) if proc_cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def run_claude(command, cwd, *, wrapper=False):
    """One Claude Code handler run; `wrapper` is the `if: "Bash(*pr-create.sh*)"` handler, which passes --wrapper."""
    payload = {"tool_input": {"command": command}, "cwd": str(cwd), "tool_use_id": "toolu_01"}
    return invoke(json.dumps(payload), args=("--wrapper",) if wrapper else ())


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

    def test_malformed_or_non_object_json_outputs_nothing(self):
        self.assertEqual(invoke("not json"), "")
        self.assertEqual(invoke("[]"), "")
        self.assertEqual(invoke("null"), "")


class AntigravityDeliveryTest(unittest.TestCase):
    """Antigravity drops `reason` on an allowed tool call, so the reminder is kept for the conversation and sent as
    a system message by the PreInvocation hook, before the model's next call."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "plugin-data"
        self.data.mkdir()
        self.env = {**ENV, "PLUGIN_DATA": str(self.data)}
        self.code_repo = self.root / "code"
        make_branch(self.code_repo, ["src/app.py"])

    def tearDown(self):
        self.tmp.cleanup()

    def pre_tool(self, command, cwd, conversation="conv-1", env=None):
        payload = {
            "hookEventName": "PreToolUse",
            "conversationId": conversation,
            "cwd": str(cwd),
            "toolCall": {"id": "toolu_01", "name": "run_command", "args": {"CommandLine": command}},
        }
        return json.loads(invoke(json.dumps(payload), env=env or self.env))

    def pre_invocation(self, conversation="conv-1", env=None, **extra):
        payload = {"hookEventName": "PreInvocation", "invocationNum": 1, **extra}
        if conversation is not None:
            payload["conversationId"] = conversation
        return json.loads(invoke(json.dumps(payload), env=env or self.env))

    def assert_delivers_reminder(self, out):
        steps = out.get("injectSteps") or []
        self.assertEqual(len(steps), 1, out)
        self.assertIn("pr-erosion-check", steps[0]["systemMessage"]["systemMessage"])

    def test_reminder_reaches_the_next_model_call_once(self):
        for command in (
            "gh pr create --base main --title t",
            "bash scripts/pr-create.sh --title t",
            "bash scripts/pr-create.sh --title t || gh pr create --title t",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.pre_tool(command, self.code_repo), {"decision": "allow"})
                self.assert_delivers_reminder(self.pre_invocation())
                self.assertEqual(self.pre_invocation(), {})

    def test_another_conversation_gets_nothing(self):
        self.pre_tool("gh pr create --base main --title t", self.code_repo, conversation="conv-1")
        self.assertEqual(self.pre_invocation("conv-2"), {})
        self.assert_delivers_reminder(self.pre_invocation("conv-1"))

    def test_docs_only_branch_and_other_commands_keep_nothing(self):
        docs_repo = self.root / "docs"
        make_branch(docs_repo, ["docs/a.md"])
        self.assertEqual(self.pre_tool("gh pr create --base main --title t", docs_repo), {"decision": "allow"})
        self.assertEqual(self.pre_tool("git status", self.code_repo), {"decision": "allow"})
        self.assertEqual(self.pre_invocation(), {})

    def test_model_calls_with_nothing_kept_get_an_empty_answer(self):
        self.assertEqual(self.pre_invocation(), {})
        self.assertEqual(self.pre_invocation(conversation=None), {})
        self.assertEqual(self.pre_invocation(conversation=12), {})

    def test_conversation_id_stays_inside_the_plugin_data_folder(self):
        self.pre_tool("gh pr create --base main --title t", self.code_repo, conversation="../../escape")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["code", "plugin-data"])
        self.assert_delivers_reminder(self.pre_invocation("../../escape"))

    def test_reminders_older_than_a_day_are_dropped(self):
        self.pre_tool("gh pr create --base main --title t", self.code_repo, conversation="old")
        kept = [p for p in self.data.rglob("*") if p.is_file()]
        self.assertEqual(len(kept), 1)
        two_days_ago = time.time() - 2 * 24 * 3600
        os.utime(kept[0], (two_days_ago, two_days_ago))
        self.assertEqual(self.pre_invocation("new"), {})
        self.assertFalse(kept[0].exists())
        self.assertEqual(self.pre_invocation("old"), {})

    def test_without_plugin_data_the_temp_folder_is_used(self):
        tmpdir = self.root / "tmp"
        tmpdir.mkdir()
        env = {k: v for k, v in self.env.items() if k != "PLUGIN_DATA"}
        env["TMPDIR"] = str(tmpdir)
        self.assertEqual(self.pre_tool("gh pr create --base main --title t", self.code_repo, env=env), {"decision": "allow"})
        self.assertTrue(any(p.is_file() for p in tmpdir.rglob("*")))
        self.assert_delivers_reminder(self.pre_invocation(env=env))

    def test_reminder_falls_back_to_reason_when_it_cannot_be_kept(self):
        blocked = self.root / "not-a-folder"
        blocked.write_text("x", encoding="utf-8")
        env = {**self.env, "PLUGIN_DATA": str(blocked)}
        out = self.pre_tool("gh pr create --base main --title t", self.code_repo, env=env)
        self.assertEqual(out.get("decision"), "allow")
        self.assertIn("pr-erosion-check", out.get("reason", ""))
        out = self.pre_tool("gh pr create --base main --title t", self.code_repo, conversation=None)
        self.assertIn("pr-erosion-check", out.get("reason", ""))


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
        self.check("bash -c 'gh pr create --base same-code'", True)

    def test_option_values_are_not_base_flags(self):
        self.check("bash scripts/pr-create.sh --base main --body '--base=same-code'", True)
        self.check("bash scripts/pr-create.sh --base main -b --base=same-code", True)
        self.check("gh pr create --base main --title -B --body-file=x -t '-Bsame-code'", True)
        self.check("bash scripts/pr-create.sh --title t --base same-code", False)
        self.check("bash scripts/pr-create.sh -dB same-code", False)
        self.check("bash scripts/pr-create.sh -B=same-code --body=--base=main", False)

    def test_env_chdir_makes_the_repo_unknown(self):
        docs, code = self.root / "docs", self.root / "code"
        make_branch(docs, ["docs/a.md"])
        make_branch(code, ["src/app.py"])
        self.check("bash scripts/pr-create.sh --base main", False, cwd=docs)
        for start, other in ((docs, code), (code, docs)):
            for form in (f"-C {other}", f"-C{other}", f"--chdir {other}", f"--chdir={other}", f"--ch {other}"):
                self.check(f"env {form} bash scripts/pr-create.sh --base main", True, cwd=start)
                self.check(f"env {form} gh pr create --base main", True, cwd=start)

    def test_pr_text_in_a_found_commands_arguments_is_not_a_pr(self):
        docs = self.root / "docs"
        make_branch(docs, ["docs/a.md"])
        self.check("bash scripts/pr-create.sh --base main --title 'Document gh pr create'", False, cwd=docs)
        self.check("gh pr create --base main --body 'run gh pr create'", False, cwd=docs)
        self.check("bash scripts/pr-create.sh --base main; bash -c 'gh pr create --base main'", True, cwd=docs)
        self.check("gh pr create --base main; bash -c 'gh pr create --base main'", True, cwd=docs)
        self.check("bash scripts/pr-create.sh --base main --body \"$(gh pr create)\"", True, cwd=docs)

    def test_cd_applies_to_later_commands_in_the_same_shell(self):
        other = self.root / "elsewhere"
        other.mkdir()
        self.check(f"cd {self.repo} && bash scripts/pr-create.sh --base same-code", False, cwd=other)
        self.check(f"(cd {self.repo}); bash scripts/pr-create.sh --base same-code", True, cwd=other)
        self.check(f"(cd {self.repo}) && (bash scripts/pr-create.sh --base same-code)", True, cwd=other)
        self.check(f"(cd {self.repo} && bash scripts/pr-create.sh --base same-code)", False, cwd=other)


class WrapperHandlerTest(unittest.TestCase):
    """Claude Code runs the plain handler when `Bash(gh pr create*)` matches and the --wrapper handler when
    `Bash(*pr-create.sh*)` matches. Which handlers ran for each command is copied from real `claude --debug hooks`
    sessions (the fix-pass manual-hook-check.txt), not from the script's own predicate."""

    # (command, plain handler ran, --wrapper handler ran, reminders the agent got)
    OBSERVED = [
        ("bash scripts/pr-create.sh --title t", False, True, 1),
        ("bash scripts/pr-create.sh --title t || gh pr create --title t", True, True, 1),
        ('gh pr create --title "fix pr-create.sh"', True, True, 1),
        ("cat scripts/pr-create.sh", False, True, 0),
        ("bash scripts/pr-create.sh --title t && gh pr create --title t", True, True, 1),
        ("bash scripts/pr-create.sh --title t; gh pr create --title t", True, True, 1),
        ("bash scripts/pr-create.sh --title t | gh pr create --title t", True, True, 1),
        ("bash scripts/pr-create.sh --title t\ngh pr create --title t", True, True, 1),
        # Claude strips `VAR=x` before matching; the --wrapper check does not, so it reminds too (two, never zero).
        ("GH_TOKEN=x gh pr create --title t || bash scripts/pr-create.sh --title t", True, True, 2),
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        make_branch(self.repo, ["src/app.py"])

    def tearDown(self):
        self.tmp.cleanup()

    def reminders(self, command, plain_ran, wrapper_ran):
        outs = []
        if plain_ran:
            outs.append(run_claude(command, self.repo))
        if wrapper_ran:
            outs.append(run_claude(command, self.repo, wrapper=True))
        return sum("pr-erosion-check" in o for o in outs)

    def test_observed_sessions_get_the_observed_reminders(self):
        for command, plain_ran, wrapper_ran, expected in self.OBSERVED:
            with self.subTest(command=command):
                self.assertEqual(self.reminders(command, plain_ran, wrapper_ran), expected)

    def test_wrapper_handler_reminds_when_the_gh_handler_may_not_run(self):
        # Shapes the real sessions did not prove for the gh handler: the --wrapper run reminds as well.
        for command in (
            "bash scripts/pr-create.sh & gh pr create --title t",
            "(gh pr create --title t) || bash scripts/pr-create.sh",
            '"gh" pr create --title t || bash scripts/pr-create.sh',
            "gh  pr create --title t || bash scripts/pr-create.sh",
            "# note\ngh pr create --title t || bash scripts/pr-create.sh",
            "bash scripts/pr-create.sh $(gh pr create --title t)",
            "env gh pr create --title t || bash scripts/pr-create.sh",
            "if true; then\ngh pr create --title t\nfi\nbash scripts/pr-create.sh",
            "{ true && gh pr create --title t; } || bash scripts/pr-create.sh",
            "for x in 1; do gh pr create --title t; done; bash scripts/pr-create.sh",
        ):
            with self.subTest(command=command):
                self.assertIn("pr-erosion-check", run_claude(command, self.repo, wrapper=True))

    def test_wrapper_handler_is_quiet_without_a_wrapper_run(self):
        for command in ("cat scripts/pr-create.sh", "gh pr create --title 'pr-create.sh'", "rg pr-create.sh"):
            with self.subTest(command=command):
                self.assertEqual(run_claude(command, self.repo, wrapper=True), "")

    def test_docs_only_wrapper_is_quiet_in_both_handlers(self):
        docs = Path(self.tmp.name) / "docs"
        make_branch(docs, ["docs/a.md"])
        for wrapper in (False, True):
            self.assertEqual(run_claude("bash scripts/pr-create.sh --base main", docs, wrapper=wrapper), "")


class FailOpenTest(unittest.TestCase):
    def test_an_unexpected_error_exits_zero_without_output(self):
        # subprocess.run replaced by None makes the git call raise TypeError, which no handler in the script expects.
        code = ("import runpy, subprocess, sys; subprocess.run = None; sys.argv = [sys.argv[1]]; "
                "runpy.run_path(sys.argv[0], run_name='__main__')")
        payload = json.dumps({"tool_input": {"command": "bash scripts/pr-create.sh --base main"}, "cwd": "."})
        out = subprocess.run([sys.executable, "-c", code, str(SCRIPT)], input=payload, capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, "", ""))


class HooksConfigTest(unittest.TestCase):
    """Claude Code runs the script only when a handler's `if` permission rule matches the Bash command. The globs are
    checked with fnmatch, which is close to, but not, Claude's own matcher; the README's Tests section gives the
    manual `claude --debug hooks` check against the real matcher."""

    def bash_globs(self):
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        globs = []
        for group in config["hooks"]["PreToolUse"]:
            self.assertEqual(group.get("matcher"), "Bash")
            for handler in group["hooks"]:
                rule = handler.get("if", "")
                self.assertTrue(rule.startswith("Bash(") and rule.endswith(")"), rule)
                self.assertIn("pre_pr_reminder.py", handler["command"])
                globs.append(rule[len("Bash("):-1])
        return globs

    def assert_registered(self, command):
        globs = self.bash_globs()
        self.assertTrue(any(fnmatch.fnmatchcase(command, g) for g in globs), f"no `if` in {globs} matches {command!r}")

    def test_gh_pr_create_is_registered(self):
        self.assert_registered("gh pr create --title t")

    def test_pr_create_wrapper_is_registered(self):
        self.assert_registered("bash scripts/pr-create.sh --title t")

    def test_only_the_wrapper_handler_passes_wrapper(self):
        # Without --wrapper on the wrapper handler both handlers remind; with it on the gh handler neither may.
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        handlers = {h["if"]: h["command"] for group in config["hooks"]["PreToolUse"] for h in group["hooks"]}
        self.assertTrue(handlers["Bash(*pr-create.sh*)"].endswith(" --wrapper"), handlers)
        self.assertNotIn("--wrapper", handlers["Bash(gh pr create*)"])
        self.assertNotIn("--wrapper", ANTIGRAVITY_HOOKS_JSON.read_text(encoding="utf-8"))

    def test_each_handler_has_one_rule(self):
        # Claude's `if` takes one permission rule per handler, so each form needs its own handler.
        for glob in self.bash_globs():
            self.assertNotIn("|", glob)


if __name__ == "__main__":
    unittest.main()
