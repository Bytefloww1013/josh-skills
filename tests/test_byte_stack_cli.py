"""Run from any directory with python3 tests/test_byte_stack_cli.py.

Runs the byte-stack program end to end, the way a skill starts it: a copy of the plugin, bin/launch.sh, and a program
built from this checkout. While the Python scripts are still in the plugin, each tool must give their exit code and
their standard output for the same input. Never touches the network. Needs cargo.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {
    "assets": "bmode/scripts/assets.py",
    "audit": "audit/scripts/audit.py",
    "capture-playbook": "bmode/scripts/capture_playbook.py",
    "check-claims": "bmode/scripts/check_claims.py",
    "check-report": "bmode/references/briefs/check-report.py",
    "extract-assets": "extract-assets/scripts/extract_assets.py",
    "fill-brief": "bmode/references/briefs/fill-brief.py",
    "init": "init/scripts/init.py",
    "merge-gate": "bmode/scripts/merge_gate.py",
    "pr-review-status": "bmode/scripts/pr_review_status.py",
    "run-dir-usage": "bmode/scripts/run_dir_usage.py",
}
SECRET = "SECRET_LEAK_TOKEN"
PAYLOAD = {
    "schema_version": 1, "kind": "playbooks", "key": "deploy/a.md", "title": "Deploy", "use_when": "deploying: now",
    "steps": ["Do a thing", "Do b thing"], "verification": ["It works well"],
}
REFERENCE = {
    "id": "references/style.md", "category": "convention", "kind": "references", "key": "style.md",
    "provenance": [{"path": "ruff.toml", "key": "lint.select"}], "rationale": "Distills the linter configuration.",
    "content": "# Style\n\nFollow Ruff formatting and 100-character line limits.\n",
}
PULL_REQUEST = {
    "number": 7, "url": "https://github.com/owner/repo/pull/7", "state": "OPEN", "isDraft": False,
    "headRefOid": "a" * 40, "reviewDecision": None, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
    "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    "commits": {"nodes": [{"commit": {"committedDate": "2026-12-04T10:00:00Z", "statusCheckRollup": {"contexts": {
        "pageInfo": {"hasNextPage": False},
        "nodes": [{"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}],
    }}}}]},
    "reviews": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [
        {"id": "T1", "isResolved": False, "isOutdated": False, "path": "a.py", "line": 3, "originalLine": 3,
         "comments": {"nodes": [{"author": {"login": "dev"}, "body": "Why?", "url": "https://x/t1"}]}}]},
    "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
}


def build():
    """Build the program from this checkout and return its path."""
    cmd = ["cargo", "build", "--locked", "--quiet", "--package", "byte-stack", "--message-format=json"]
    result = subprocess.run(cmd, cwd=ROOT, stdout=subprocess.PIPE, text=True, check=True)
    messages = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    found = [Path(m["executable"]) for m in messages if m.get("executable")]
    return next(path for path in found if path.name == "byte-stack")


class CliCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="byte stack cli-")
        cls.addClassCleanup(temp.cleanup)
        cls.shared = Path(temp.name).resolve()
        cls.skills = cls.shared / "byte-stack/skills"
        shutil.copytree(ROOT / "plugins/byte-stack", cls.shared / "byte-stack")
        machine = os.uname()
        program = cls.skills / f"bmode/bin/{machine.sysname.lower()}-{machine.machine}/byte-stack"
        program.parent.mkdir(exist_ok=True)
        shutil.copy2(build(), program)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="byte stack cli-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.write("bin/gh", '#!/bin/sh\ncat "$FAKE_PR"\n').chmod(0o755)
        reply = {"data": {"repository": {"pullRequest": PULL_REQUEST}}}
        pr = self.write("pr.json", json.dumps(reply))
        dropped = ("GIT_", "CLAUDE_", "BYTE_STACK_", "GEMINI_")
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(dropped)}
        self.env |= {
            "HOME": str(self.tmp), "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CODEX_HOME": str(self.tmp / "codex"),
            "GEMINI_HOME": str(self.tmp / "gemini"),
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_PR": str(pr),
        }
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, env=self.env)

    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def start(self, cmd, stdin):
        return subprocess.run([str(part) for part in cmd], cwd=self.repo, env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=120)

    def rust(self, tool, *args, code=0, stdin=""):
        result = self.start(["sh", self.skills / "bmode/bin/launch.sh", "byte-stack", tool, *args], stdin)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def same(self, tool, *args, code=0, stdin=""):
        """Run the program and the script it replaces, and compare what they print."""
        new = self.rust(tool, *args, code=code, stdin=stdin)
        script = self.skills / SCRIPTS[tool]
        if script.is_file():
            old = self.start([sys.executable, "-I", "-B", script, *args], stdin)
            self.assertEqual((new.returncode, new.stdout), (old.returncode, old.stdout), f"{tool} {args}: {old.stderr}")
        return new.stdout


class ToolTests(CliCase):
    def test_every_tool_starts_and_never_prints_a_refused_argument(self):
        for tool in SCRIPTS:
            with self.subTest(tool=tool):
                self.assertIn("usage: ", self.rust(tool, "--help").stdout.lower())
                refused = self.rust(tool, f"--{SECRET}", code=2)
                self.assertNotIn(SECRET, refused.stdout + refused.stderr)

    def test_assets_lists_expands_and_checks_a_run(self):
        self.write("repo/.byte-stack/playbooks/own.md", "---\nskills: bmode\n---\n# Own\n\nUse when: testing\n\n1. Go.\n")
        self.same("assets", "list-playbooks")
        for kind in ("playbooks", "references", "scripts"):
            self.same("assets", "list", kind)
        self.same("assets", "expand", "playbooks", "feature")
        self.same("assets", "resolve", "playbooks", "own")
        manifest = self.tmp / "manifest.json"
        self.rust("assets", "record", "--out", manifest)
        self.same("assets", "check", "--manifest", manifest)

    def test_init_makes_the_folders_once(self):
        self.rust("init")
        self.assertTrue((self.repo / ".byte-stack").is_dir())
        self.same("init")

    def test_run_dir_usage_measures_the_same_bytes(self):
        self.write("runs/a/target/big.bin", "x" * 3_000_000)
        self.write("runs/b/small.txt", "y")
        self.same("run-dir-usage", self.tmp / "runs")
        self.same("run-dir-usage", self.tmp / "runs", "--max-gb", "0.001", "--json", code=1)

    def test_a_filled_brief_and_the_check_of_its_report(self):
        self.same("fill-brief", "--keys", "docs-review-finder")
        keys = [line.split(":")[0] for line in self.same("fill-brief", "--keys", "scout").splitlines()]
        values = {key: "text" for key in keys if key not in ("BASE_SHA", "REPO_ROOT", "READ_CAP")}
        values["RUN_DIR"] = str(self.tmp / "run")
        file = self.write("values.json", json.dumps(values))
        self.same("fill-brief", "scout", "--values", file)
        self.assertTrue((self.tmp / "run/brief.md").is_file())
        checked = self.rust("check-report", "scout", self.tmp / "run/brief.md", code=1).stdout
        self.assertIn("- missing heading: ## Summary\n", checked)
        self.assertNotIn("COMPLETE | GAPS", checked)

    def test_a_claim_is_checked_against_the_repository(self):
        self.write("repo/a.txt", "one\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "a.txt"], check=True, env=self.env)
        body = self.write("body.md", "The file has one line.\n")
        for expected, code in (("one", 0), ("two", 1)):
            claims = f"CLAIM the file says {expected} || CHECK git grep -q {expected} -- a.txt\n"
            self.same("check-claims", "--repo", self.repo, "--claims", self.write("claims.txt", claims), "--json", body,
                      code=code)

    def test_a_captured_playbook_is_written_once(self):
        text = json.dumps(PAYLOAD)
        self.same("capture-playbook", "write", "--stdin", "--dry-run", "--json", stdin=text)
        self.rust("capture-playbook", "write", "--stdin", stdin=text)
        self.assertIn("# Deploy", (self.repo / ".byte-stack/playbooks/deploy/a.md").read_text(encoding="utf-8"))
        self.same("capture-playbook", "write", "--stdin", "--json", stdin=text)
        changed = json.dumps(PAYLOAD | {"title": "Other"})
        self.same("capture-playbook", "write", "--stdin", "--json", stdin=changed, code=3)

    def test_extract_assets_reads_the_repository_and_writes_only_what_is_approved(self):
        self.write("repo/ruff.toml", '[lint]\nselect = ["E"]\n')
        self.write("repo/Makefile", "test:\n\tpython3 -m unittest\n")
        self.write("repo/AGENTS.md", "# Notes\n\nRun `make test`.\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True, env=self.env)
        self.assertIn("ruff.toml", self.same("extract-assets", "inventory"))
        text = json.dumps({"schema_version": 1, "candidates": [REFERENCE]})
        self.same("extract-assets", "write", "--stdin", "--json", "--dry-run", stdin=text)
        self.rust("extract-assets", "write", "--stdin", stdin=text, code=1)
        target = self.repo / ".byte-stack/references/style.md"
        self.assertFalse(target.exists())
        self.rust("extract-assets", "write", "--stdin", "--approve", REFERENCE["id"], stdin=text)
        self.assertEqual(target.read_text(encoding="utf-8"), REFERENCE["content"])

    def test_the_pull_request_tools_name_what_blocks(self):
        url = PULL_REQUEST["url"]
        self.same("pr-review-status", url, "--json", code=1)
        report = json.loads(self.rust("merge-gate", url, "--json", code=1).stdout)
        self.assertEqual(report["repo_check"], "absent")
        self.assertEqual(len(report["blockers"]), 2)

    def test_the_host_antigravity_install_does_not_reach_the_tests(self):
        host = self.tmp / "host"
        stale = host / "config/plugins/byte-stack/skills/bmode"
        shutil.copytree(self.skills / "bmode", stale)
        (stale / "SKILL.md").write_text("an older copy\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GEMINI_HOME": str(host)}):
            self.setUp()
            self.test_the_pull_request_tools_name_what_blocks()
        # The same install does block once the tools see it, so the check above can fail.
        self.env["GEMINI_HOME"] = str(host)
        report = json.loads(self.rust("merge-gate", PULL_REQUEST["url"], "--json", code=1).stdout)
        self.assertEqual(len(report["blockers"]), 3)

    def test_the_audit_plan_is_the_same(self):
        plans = []
        script = self.skills / SCRIPTS["audit"]
        self.rust("audit", "plan", "bmode", "--out", self.tmp / "new")
        plans.append(json.loads((self.tmp / "new/static.json").read_text(encoding="utf-8")))
        if script.is_file():
            old = self.start([sys.executable, "-I", "-B", script, "plan", "bmode", "--out", self.tmp / "old"], "")
            self.assertEqual(old.returncode, 0, old.stderr)
            self.assertEqual(plans[0], json.loads((self.tmp / "old/static.json").read_text(encoding="utf-8")))
        self.rust("audit", "report", self.tmp / "new")
        self.assertIn("## Summary", (self.tmp / "new/report.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
