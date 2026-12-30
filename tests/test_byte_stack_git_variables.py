"""Run from any directory with python3 tests/test_byte_stack_git_variables.py.

Git sets GIT_DIR and others for its own hooks. No shipped byte-stack program may take them for the repository to work on
(#217). Each test starts a program through its launcher in a subfolder of a repository and of a linked worktree, with
the variables set to another repository, and expects the answer for the folder. To run the tests against another build,
set BYTE_STACK_BIN and BYTE_STACK_HOOK_BIN, which the launcher reads.
"""
import ast
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks
from test_byte_stack_audit import build_synthetic_plugin
from test_byte_stack_routing import host_program

ROOT = Path(__file__).resolve().parents[1]
BMODE = ROOT / "plugins/byte-stack/skills/bmode"
LAUNCH = BMODE / "bin/launch.sh"
CLEAN = {
    **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CLAUDE_", "HANDOFF_", "GEMINI_"))},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
# Like the real gh, `repo view` finds the repository through Git. The pull request names the repository of the query.
FAKE_GH = f"""#!{sys.executable}
import json, subprocess, sys
if sys.argv[1:3] == ["repo", "view"]:
    sys.exit(subprocess.run(["git", "config", "remote.origin.url"]).returncode)
query = dict(arg.split("=", 1) for arg in sys.argv if arg.startswith(("owner=", "name=")))
last = {{"pageInfo": {{"hasNextPage": False}}, "nodes": []}}
first = {{"pageInfo": {{"hasPreviousPage": False}}, "nodes": []}}
commit = {{"committedDate": "2026-12-04T10:00:00Z", "statusCheckRollup": {{"contexts": last}}}}
print(json.dumps({{"data": {{"repository": {{"pullRequest": {{
    "url": f"https://github.com/{{query['owner']}}/{{query['name']}}/pull/7", "state": "OPEN", "isDraft": False,
    "headRefOid": "a" * 40, "reviewDecision": None, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
    "latestOpinionatedReviews": last, "commits": {{"nodes": [{{"commit": commit}}]}}, "reviews": first,
    "reviewThreads": last, "comments": first}}}}}}}}))
"""


def git(folder, *args):
    result = subprocess.run(["git", "-C", str(folder), *args], env=CLEAN, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def commit(root, files):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "change")


def make_repo(root, files):
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    commit(root, files)
    return root


class GitVariableTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="git variables ")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / "home"
        self.home.mkdir()
        self.repo = make_repo(self.temp / "repo", {"Makefile": "test:\n\ttrue\n", "sub/a.txt": "a\n"})
        git(self.repo, "config", "remote.origin.url", "right/repo")
        self.linked = self.temp / "linked"
        git(self.repo, "worktree", "add", "-q", "-b", "linked", str(self.linked))
        commit(self.linked, {"ruff.toml": "line-length = 100\n"})
        self.other = make_repo(self.temp / "other", {"AGENTS.md": "# Other\n"})
        git(self.other, "config", "remote.origin.url", "wrong/other")

    def for_each_case(self, check, other=None, roots=None):
        """Calls check(root, env) for both checkouts, with each variable alone and with all five as in a Git hook.

        The other repository, which the variables name, has to stay as it was.
        """
        other = other or self.other
        before = sorted(other.rglob("*"))
        together = git_env.redirects(other)
        for root in roots or (self.repo, self.linked):
            for variables in (*({name: value} for name, value in together.items()), together):
                with self.subTest(root=root.name, variables=list(variables)):
                    check(root, {**CLEAN, "HOME": str(self.home), **variables})
                    self.assertEqual(sorted(other.rglob("*")), before)

    def launch(self, root, env, *args, stdin="", launcher=LAUNCH):
        """The output of a shipped program that starts in a subfolder of the checkout."""
        result = subprocess.run(["/bin/sh", str(launcher), *map(str, args)], cwd=root / "sub", env=env, input=stdin,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_init_creates_the_folder_at_the_root_of_the_checkout(self):
        def check(root, env):
            self.launch(root, env, "byte-stack", "init")
            made = [path.relative_to(self.temp) for path in self.temp.rglob(".byte-stack")]
            for path in made:
                shutil.rmtree(self.temp / path)
            self.assertEqual(made, [Path(root.name, ".byte-stack")])

        self.for_each_case(check)

    def test_extract_assets_lists_the_files_of_the_checkout(self):
        files = {self.repo: {"Makefile"}, self.linked: {"Makefile", "ruff.toml"}}

        def check(root, env):
            data = json.loads(self.launch(root, env, "byte-stack", "extract-assets", "inventory", "--bmode", BMODE))
            self.assertEqual({item["path"] for items in data["categories"].values() for item in items}, files[root])

        self.for_each_case(check)

    def test_handoff_guard_asks_for_a_handoff_at_the_root_of_the_checkout(self):
        usage = {"input_tokens": 100, "output_tokens": 1}
        entry = {"type": "assistant", "isSidechain": False, "message": {"model": "claude-sonnet-4-5", "usage": usage}}
        write(self.temp, {"transcript.jsonl": json.dumps(entry) + "\n"})

        def check(root, env):
            event = {"hook_event_name": "UserPromptSubmit", "session_id": uuid.uuid4().hex, "cwd": str(root / "sub"),
                     "transcript_path": str(self.temp / "transcript.jsonl")}
            output = self.launch(root, {**env, "HANDOFF_AT": "1"}, "byte-stack-hook", stdin=json.dumps(event))
            self.assertIn(f"{root}/handoff/handoff-", output)

        self.for_each_case(check)

    def test_fill_brief_names_the_root_and_the_commit_of_the_checkout(self):
        run_dir = self.temp / "run"

        def brief(root, env, name):
            """A brief whose root and commits come from Git, because the values leave them out."""
            keys = {line.split(":")[0] for line in self.launch(root, CLEAN, "byte-stack", "fill-brief", "--keys", name)
                    .splitlines()} - {"REPO_ROOT", "BASE_SHA", "EXPECTED_HEAD", "READ_CAP"}
            given = {"PLAYBOOK": "bug-fix.md", "RUN_DIR": str(run_dir)}
            write(self.temp, {"values.json": json.dumps({key: given.get(key, "none") for key in keys})})
            shutil.rmtree(run_dir, ignore_errors=True)
            return self.launch(root, env, "byte-stack", "fill-brief", name, "--values", self.temp / "values.json")

        def check(root, env):
            self.assertIn(f"- **Checkout:** `{root}`\n", brief(root, env, "scout"))
            self.assertIn(f"based on `{git(root, 'rev-parse', 'HEAD')}`\n", brief(root, env, "implementor"))

        self.for_each_case(check)

    def test_pr_review_status_asks_about_the_repository_of_the_checkout(self):
        gh = self.temp / "bin/gh"
        write(gh.parent, {"gh": FAKE_GH})
        gh.chmod(0o755)

        def check(root, env):
            env["PATH"] = f"{gh.parent}{os.pathsep}{env['PATH']}"
            status = json.loads(self.launch(root, env, "byte-stack", "pr-review-status", "7", "--json"))
            self.assertEqual(status["pr"], "https://github.com/right/repo/pull/7")

        self.for_each_case(check)

    def test_plugin_drift_guard_fetches_in_the_marketplace_clone(self):
        def manifest(version):
            return {"plugins/byte-stack/.claude-plugin/plugin.json": json.dumps({"version": version})}

        def marketplace(name, clone, version):
            """A clone from before the repository of this marketplace got the version."""
            source = {"plugins": [{"name": "byte-stack", "source": "./plugins/byte-stack"}]}
            files = {".claude-plugin/marketplace.json": json.dumps(source), **manifest("1.0.0")}
            origin = make_repo(self.temp / name, files)
            git(self.temp, "clone", "-q", str(origin), str(clone))
            commit(origin, manifest(version))

        marketplace("right origin", self.home / ".claude/plugins/marketplaces/market", "2.0.0")
        marketplace("wrong origin", self.temp / "wrong clone", "9.0.0")
        latest = self.home / ".claude/plugin-drift-state/latest-market.json"

        def check(root, env):
            latest.unlink(missing_ok=True)
            self.launch(root, env, "byte-stack-hook", "--refresh-marketplace", "market", "byte-stack")
            self.assertEqual(json.loads(latest.read_text(encoding="utf-8"))["version"], "2.0.0")

        self.for_each_case(check, other=self.temp / "wrong clone")

    def test_audit_plans_from_the_commit_and_the_state_of_the_checkout(self):
        source, _plugin = build_synthetic_plugin(self.temp / "source", source_mode=True)
        commit(source, {"sub/a.txt": "a\n"})
        linked = self.temp / "linked source"
        git(source, "worktree", "add", "-q", "-b", "linked", str(linked))
        commit(linked, {"sub/b.txt": "b\n"})
        folder = self.temp / "audit"

        def check(root, env):
            shutil.rmtree(folder, ignore_errors=True)
            launcher = root / "plugins/byte-stack/skills/bmode/bin/launch.sh"
            env.setdefault("BYTE_STACK_BIN", str(host_program()))  # the synthetic plugin has no program of its own
            self.launch(root, env, "byte-stack", "audit", "plan", "alpha", "--out", folder, launcher=launcher)
            plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual((plan["head"], plan["cleanliness"]), (git(root, "rev-parse", "--short", "HEAD"), "clean"))

        self.for_each_case(check, roots=(source, linked))


def starts_git(tree):
    """A list that starts with "git", or a call of a `run` or `command` helper whose first argument is "git"."""
    for node in ast.walk(tree):
        words = node.elts if isinstance(node, ast.List) else []
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            words = node.args if name in ("run", "command") else []
        if words and isinstance(words[0], ast.Constant) and words[0].value == "git":
            return True
    return False


def loads_helper(tree):
    return any(isinstance(node, ast.ImportFrom) and node.module == "git_env"
               or isinstance(node, ast.Import) and "git_env" in {name.name for name in node.names}
               for node in tree.body)


class HelperTests(unittest.TestCase):
    def test_every_module_that_starts_git_loads_the_helper(self):
        trees = {path.name: ast.parse(path.read_text(encoding="utf-8")) for path in (ROOT / "tests").glob("*.py")}
        starting = {name for name, tree in trees.items() if starts_git(tree)}
        self.assertLess({"test_evals.py", "check_byte_stack_claude_live.py"}, starting)
        self.assertEqual(sorted(name for name in starting if not loads_helper(trees[name])), [])

    def test_the_word_git_alone_needs_no_helper(self):
        for code, starts in (('self.assertIn("git", text)', False), ('for tool in ("git", "rg"): pass', False),
                             ('shutil.which("git")', False), ('subprocess.run(["git", "init"])', True),
                             ('self.command("git", "init")', True)):
            with self.subTest(code=code):
                self.assertEqual(starts_git(ast.parse(code)), starts)
        for code in ("import git_env", "from git_env import redirects"):
            with self.subTest(code=code):
                self.assertTrue(loads_helper(ast.parse(code)))


if __name__ == "__main__":
    unittest.main()
