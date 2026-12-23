"""Run from any directory with python3 tests/test_byte_stack_merge_gate.py.

Covers bmode's scripts/merge_gate.py: what it blocks on, what it prints, its exit codes, and that it never merges. Also
checks that the skills and playbooks name the command instead of repeating its steps. A fake `gh` on PATH answers with the
PR in FAKE_PR, and from the second read on with the one in FAKE_PR_2 when that file exists.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_byte_stack_pr_review_status import HEAD, check_run, contexts, pull_request, thread

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "plugins/byte-stack/skills"
SCRIPT = SKILLS / "bmode/scripts/merge_gate.py"
URL = "https://github.com/owner/repo/pull/7"
MOVED = "c" * 40
MERGE = f"gh pr merge {URL} --squash --match-head-commit {HEAD}"
RECOVERY = "Recovery steps:"

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$1 $2" >> "$FAKE_CALLS"
case "$1 $2" in
  "repo view") echo "owner/current" ;;
  "api graphql")
    reads=$(wc -l < "$FAKE_CALLS")
    [ -n "$FAKE_FAIL_FROM" ] && [ "$reads" -ge "$FAKE_FAIL_FROM" ] && { echo "HTTP 502" >&2; exit 1; }
    if [ "$reads" -gt 1 ] && [ -f "$FAKE_PR_2" ]; then cat "$FAKE_PR_2"; else cat "$FAKE_PR"; fi ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""


def reply(pr):
    return json.dumps({"data": {"repository": {"pullRequest": pr}}})


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="byte stack merge gate-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        self.calls = self.tmp / "calls"
        self.run_dir = self.tmp / "run dir"
        self.run_dir.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "FAKE_FAIL_FROM")}
        self.env |= {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.tmp),
                     "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CODEX_HOME": str(self.tmp / "codex"),
                     "FAKE_PR": str(self.tmp / "pr.json"), "FAKE_PR_2": str(self.tmp / "pr2.json"),
                     "FAKE_CALLS": str(self.calls)}
        self.answer(pull_request())

    def answer(self, pr, second=None):
        (self.tmp / "pr.json").write_text(reply(pr), encoding="utf-8")
        if second is not None:
            (self.tmp / "pr2.json").write_text(reply(second), encoding="utf-8")

    def gate(self, *args, code, script=SCRIPT):
        self.calls.write_text("", encoding="utf-8")
        result = subprocess.run([sys.executable, "-I", str(script), *(args or (URL,))], env=self.env, cwd=self.tmp,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("pr merge", self.calls.read_text(encoding="utf-8"))
        if code != 0:
            self.assertNotIn("gh pr merge", result.stdout)
        return result

    def install(self):
        """Copy bmode to a versioned plugin cache folder and register it as the current Claude Code install."""
        plugin = self.tmp / "claude/plugins/cache/josh-skills/byte-stack/1.0.0"
        self.copy_plugin(plugin)
        self.register(plugin, "1.0.0")
        return plugin

    def copy_plugin(self, plugin):
        shutil.copytree(SKILLS / "bmode", plugin / "skills/bmode", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "plugins/byte-stack/.claude-plugin", plugin / ".claude-plugin")

    def register(self, plugin, version):
        (self.tmp / "claude/plugins/installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
            "byte-stack@josh-skills": [{"scope": "user", "installPath": str(plugin), "version": version,
                                        "gitCommitSha": "d" * 40}]}}), encoding="utf-8")

    def record(self, plugin=ROOT / "plugins/byte-stack", watch=()):
        manifest = self.run_dir / "manifest.json"
        argv = [sys.executable, str(plugin / "skills/bmode/scripts/assets.py"), "record", "--out", str(manifest)]
        argv += ["--watch", *map(str, watch)] if watch else []
        result = subprocess.run(argv, env=self.env, cwd=self.tmp, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return manifest


class PassTests(GateTest):
    def test_clear_pr_prints_the_reading_the_locked_merge_command_and_the_sha_on_its_own_line(self):
        out = self.gate(URL, "--manifest", str(self.record()), code=0).stdout
        self.assertIn("No new actionable findings.", out)
        self.assertIn("after the head", out)
        self.assertIn(MERGE, out.splitlines())
        self.assertIn(HEAD, out.splitlines())
        self.assertNotIn(RECOVERY, out)
        self.assertNotIn("No --manifest", out)
        self.assertEqual(self.calls.read_text(encoding="utf-8").splitlines(), ["api graphql", "api graphql"])

    def test_it_lists_what_a_script_cannot_judge(self):
        out = self.gate(code=0).stdout
        self.assertIn("The user approved this merge.", out)
        self.assertIn("Every review finding has a recorded outcome", out)
        self.assertIn("Seen on this head: ci (success), docs (skipped), legacy (success).", out)

    def test_no_checks_passes_and_says_so(self):
        pr = pull_request()
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        self.answer(pr)
        self.assertIn("No checks were seen on this head. A workflow that has not started yet looks the same",
                      self.gate(code=0).stdout)

    def test_a_replaced_check_run_is_not_listed(self):
        pr = pull_request()
        contexts(pr)["nodes"] = [check_run("ci", "FAILURE", workflow="ci", database_id=1),
                                 check_run("ci", "SUCCESS", workflow="ci", database_id=2)]
        self.answer(pr)
        self.assertIn("Seen on this head: ci (success).", self.gate(code=0).stdout)

    def test_without_a_manifest_it_says_what_was_not_checked(self):
        line = "No --manifest was given, so the drift check did not cover watched files"
        self.assertIn(line, self.gate(code=0).stdout)
        out = self.gate(URL, "--scan", str(self.run_dir), code=0).stdout
        self.assertIn(line, out)
        self.assertNotIn("or pinned paths", out)

    def test_method_changes_only_the_printed_command(self):
        for method in ("squash", "merge", "rebase"):
            out = self.gate(URL, "--method", method, code=0).stdout
            self.assertIn(f"gh pr merge {URL} --{method} --match-head-commit {HEAD}", out)

    def test_number_uses_the_repo_and_prints_the_url(self):
        self.assertIn(MERGE, self.gate("7", "--repo", "owner/repo", code=0).stdout)

    def test_json_holds_the_result_and_the_command(self):
        data = json.loads(self.gate(URL, "--json", code=0).stdout)
        self.assertEqual((data["result"], data["head"], data["merge_command"]), ("passed", HEAD, MERGE))
        self.assertEqual((data["blockers"], data["errors"], data["recovery_steps"]), ([], [], []))

    def test_a_character_the_output_encoding_lacks_does_not_fail(self):
        pr = pull_request()
        pr["comments"]["nodes"][1]["body"] = "café \ud83d"
        self.answer(pr)
        self.env["PYTHONIOENCODING"] = "ascii"
        result = subprocess.run([sys.executable, str(SCRIPT), URL], env=self.env, cwd=self.tmp, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_clean_installed_run_prints_no_cache_path(self):
        plugin = self.install()
        script = plugin / "skills/bmode/scripts/merge_gate.py"
        result = self.gate(URL, "--manifest", str(self.record(plugin)), code=0, script=script)
        self.assertNotIn("plugins/cache", result.stdout + result.stderr)


class BlockTests(GateTest):
    def test_unresolved_thread_blocks_and_is_named(self):
        pr = pull_request()
        pr["reviewThreads"]["nodes"].append(thread("T_open"))
        self.answer(pr)
        out = self.gate(code=1).stdout
        self.assertIn("thread T_open", out)
        self.assertIn("- blocked: 1 unresolved review thread(s)", out)
        self.assertIn("ok: loaded=", out)
        self.assertNotIn("CLEAR", out)

    def test_running_check_is_the_only_blocker(self):
        pr = pull_request()
        contexts(pr)["nodes"] = [check_run("ci", None, status="IN_PROGRESS")]
        self.answer(pr)
        data = json.loads(self.gate(URL, "--json", code=1).stdout)
        self.assertEqual(data["blockers"], ["checks still running: ci"])
        self.assertEqual(data["checks_seen"], ["ci (in_progress)"])

    def test_moved_head_blocks_and_names_the_new_head(self):
        self.answer(pull_request(), second=pull_request(headRefOid=MOVED))
        out = self.gate(code=1).stdout
        self.assertIn(f"- blocked: the head moved to {MOVED} while the checks ran", out)

    def test_changed_watched_file_blocks_with_recovery_steps(self):
        rules = self.tmp / "AGENTS.md"
        rules.write_text("old\n", encoding="utf-8")
        manifest = self.record(watch=[rules])
        rules.write_text("new\n", encoding="utf-8")
        out = self.gate(URL, "--manifest", str(manifest), code=1).stdout
        self.assertIn(f"watched changed: {rules}", out)
        self.assertIn("- blocked: watched files changed or removed: 1", out)
        self.assertIn(RECOVERY, out)
        self.assertNotIn("CLEAR", out)

    def test_plugin_update_during_the_run_blocks_names_the_new_root_and_warns_about_saving(self):
        old = self.install()
        manifest = self.record(old)
        new = old.parent / "1.1.0"
        self.copy_plugin(new)
        (new / "skills/bmode/playbooks/shipping.md").write_text("changed\n", encoding="utf-8")
        self.register(new, "1.1.0")
        (old / ".orphaned_at").write_text("1", encoding="utf-8")
        result = self.gate(URL, "--manifest", str(manifest), code=1, script=old / "skills/bmode/scripts/merge_gate.py")
        self.assertIn(f"root={new / 'skills/bmode'}", result.stdout)
        self.assertIn("changed: playbooks/shipping.md", result.stdout)
        self.assertIn("orphaned:", result.stdout)
        for words in ("Fix each file", "superseded by:", "again from the new root", "Apply any new gate", "record --out",
                      "run the merge gate again"):
            self.assertIn(words, result.stdout.split(RECOVERY)[1])
        self.assertIn(".log name", result.stderr)

    def test_output_saved_as_log_passes_the_next_scan_and_as_txt_does_not(self):
        manifest = self.record()
        pin = "/home/u/.claude/plugins/cache/m/p/1.2.3/x"
        (self.run_dir / "pr7-gate.log").write_text(pin, encoding="utf-8")
        self.gate(URL, "--manifest", str(manifest), code=0)
        (self.run_dir / "pr7-gate.txt").write_text(pin, encoding="utf-8")
        out = self.gate(URL, "--manifest", str(manifest), code=1).stdout
        self.assertIn("- blocked: pinned plugin cache paths found: 1", out)
        self.assertIn(RECOVERY, out)

    def test_review_and_drift_blockers_are_shown_in_one_run(self):
        (self.run_dir / "notes.md").write_text("~/.claude/plugins/cache/m/p/1.2.3/x", encoding="utf-8")
        self.answer(pull_request(isDraft=True))
        out = self.gate(URL, "--scan", str(self.run_dir), code=1).stdout
        self.assertIn("- blocked: the PR is a draft", out)
        self.assertIn("- blocked: pinned plugin cache paths found: 1", out)


class CannotRunTests(GateTest):
    def test_missing_manifest_is_unknown_and_still_shows_the_review_blockers(self):
        self.answer(pull_request(isDraft=True))
        result = self.gate(URL, "--manifest", str(self.run_dir / "none.json"), code=2)
        self.assertIn("- could not run: drift check:", result.stdout)
        self.assertIn("- blocked: the PR is a draft", result.stdout)
        self.assertIn("== Merge gate: UNKNOWN ==", result.stdout)
        self.assertIn("Stop and report", result.stdout)
        self.assertNotIn("Run the merge gate again", result.stdout)
        self.assertIn("could not run: drift check:", result.stderr)

    def test_malformed_and_empty_manifest_are_unknown(self):
        bad = self.run_dir / "manifest.json"
        bad.write_text("{", encoding="utf-8")
        for value in (str(bad), ""):
            self.gate(URL, "--manifest", value, code=2)

    def test_missing_gh_is_unknown(self):
        self.env["PATH"] = str(self.tmp / "empty")
        for args in ((URL,), ("7",)):
            result = self.gate(*args, code=2)
            self.assertIn("gh did not start", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_failing_gh_is_unknown_on_either_read(self):
        self.env["FAKE_FAIL_FROM"] = "1"
        self.assertIn("HTTP 502", self.gate(code=2).stderr)
        self.env["FAKE_FAIL_FROM"] = "2"
        self.assertIn("- could not run: second read of the head commit: gh api graphql: HTTP 502", self.gate(code=2).stdout)

    def test_malformed_answers_are_unknown(self):
        running_without_a_state = pull_request()
        contexts(running_without_a_state)["nodes"] = [check_run("ci", None, status=None)]
        answers = ("", "not json", "[]", '{"data": {"repository": null}}', reply(None), reply({}),
                   reply(pull_request(headRefOid=None)), reply(pull_request(headRefOid="$(id)")),
                   reply(pull_request(url="https://x/ --admin")), reply(running_without_a_state))
        for answer in answers:
            with self.subTest(answer=answer[:60]):
                (self.tmp / "pr.json").write_text(answer, encoding="utf-8")
                self.assertEqual(self.gate(code=2).stdout, "")

    def test_bad_arguments_are_unknown_and_not_repeated(self):
        for args in (("SECRET",), ("",), ("²",), (f"{URL}/files",), ("7", "--repo", "SECRET"), (URL, "--method", "SECRET"),
                     (URL, "--SECRET"), (URL, "SECRET")):
            with self.subTest(args=args):
                result = self.gate(*args, code=2)
                self.assertNotIn("SECRET", result.stdout + result.stderr)
                self.assertEqual(self.calls.read_text(encoding="utf-8"), "")


class WordingTests(unittest.TestCase):
    """The steps live in the command. A copy in a skill or playbook goes stale."""

    MERGING = ("bmode/SKILL.md", "issue-queue/SKILL.md", *(f"bmode/playbooks/{name}.md" for name in (
        "shipping", "babysit", "opening-a-pr", "autonomous-run", "autopilot-stack", "autopilot-full")))

    def test_no_skill_or_playbook_names_the_review_check_script(self):
        files = [p for p in (ROOT / "plugins").rglob("*.md") if "skills" in p.relative_to(ROOT).parts]
        self.assertGreater(len(files), 50)
        self.assertEqual([str(p.relative_to(ROOT)) for p in files
                          if "pr_review_status" in p.read_text(encoding="utf-8")], [])

    def test_each_file_that_merges_names_the_merge_gate(self):
        for name in self.MERGING:
            self.assertTrue("merge_gate.py" in (SKILLS / name).read_text(encoding="utf-8"), name)


if __name__ == "__main__":
    unittest.main()
