"""Run from any directory with python3 tests/test_byte_stack_merge_gate.py.

Covers byte-stack merge-gate: what it blocks on, what it prints, its exit codes, and that it never merges. Also
checks that the skills and playbooks name the command instead of repeating its steps. A fake `gh` on PATH answers with the
PR in FAKE_PR, and from the second read on with the one in FAKE_PR_2 when that file exists. From call FAKE_FAIL_FROM on it
prints FAKE_STDERR and fails, and from call FAKE_HANG_FROM on it never answers.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

# Git sets these for its own hooks, where they would point the Git calls below at another repository.
for _name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
    os.environ.pop(_name, None)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_byte_stack_pr_review_status import HEAD, check_run, contexts, pull_request, thread

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "plugins/byte-stack/skills"
LAUNCH = SKILLS / "bmode/bin/launch.sh"
URL = "https://github.com/owner/repo/pull/7"
MOVED = "c" * 40
MERGE = f"gh pr merge {URL} --squash --match-head-commit {HEAD}"
RECOVERY = "Recovery steps:"

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$1 $2" >> "$FAKE_CALLS"
reads=$(wc -l < "$FAKE_CALLS")
[ -n "$FAKE_HANG_FROM" ] && [ "$reads" -ge "$FAKE_HANG_FROM" ] && exec sleep 10
[ -n "$FAKE_FAIL_FROM" ] && [ "$reads" -ge "$FAKE_FAIL_FROM" ] && { echo "${FAKE_STDERR:-HTTP 502}" >&2; exit 1; }
case "$1 $2" in
  "repo view") echo "owner/current" ;;
  "api graphql")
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
        self.env = {k: v for k, v in os.environ.items() if k not in (
            "CLAUDE_PROJECT_DIR", "FAKE_FAIL_FROM", "FAKE_STDERR", "FAKE_HANG_FROM", "BYTE_STACK_GH_TIMEOUT",
            "BYTE_STACK_DRIFT_TIMEOUT")}
        self.env |= {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.tmp),
                     "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"), "CODEX_HOME": str(self.tmp / "codex"),
                     "GEMINI_HOME": str(self.tmp / "gemini"),
                     "FAKE_PR": str(self.tmp / "pr.json"), "FAKE_PR_2": str(self.tmp / "pr2.json"),
                     "FAKE_CALLS": str(self.calls)}
        self.answer(pull_request())

    def answer(self, pr, second=None):
        (self.tmp / "pr.json").write_text(reply(pr), encoding="utf-8")
        if second is not None:
            (self.tmp / "pr2.json").write_text(reply(second), encoding="utf-8")

    def gate(self, *args, code, launch=LAUNCH, cwd=None):
        self.calls.write_text("", encoding="utf-8")
        result = subprocess.run(["/bin/sh", str(launch), "byte-stack", "merge-gate", *(args or (URL,))], env=self.env, cwd=cwd or self.tmp,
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
        argv = ["/bin/sh", str(plugin / "skills/bmode/bin/launch.sh"), "byte-stack", "assets", "record", "--out", str(manifest)]
        argv += ["--watch", *map(str, watch)] if watch else []
        result = subprocess.run(argv, env=self.env, cwd=self.tmp, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return manifest

    def next(self, *args, cwd=None):
        """Return the lines under `Next:` of a blocked gate."""
        lines = self.gate(URL, *args, code=1, cwd=cwd).stdout.split("\nNext:\n")[1].splitlines()
        return [line[2:] for line in lines[:lines.index("A script can't judge these. Confirm each one before you merge:")]]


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

    def test_a_character_the_locale_lacks_does_not_fail(self):
        pr = pull_request()
        pr["comments"]["nodes"][1]["body"] = "café 🙂"
        self.answer(pr)
        self.env["LC_ALL"] = "C"
        result = subprocess.run(["/bin/sh", str(LAUNCH), "byte-stack", "merge-gate", URL], env=self.env, cwd=self.tmp, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_clean_installed_run_prints_no_cache_path(self):
        plugin = self.install()
        launch = plugin / "skills/bmode/bin/launch.sh"
        result = self.gate(URL, "--manifest", str(self.record(plugin)), code=0, launch=launch)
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

    def test_a_blocker_that_only_the_second_read_shows_blocks(self):
        failed, queued, commented = pull_request(), pull_request(), pull_request()
        contexts(failed)["nodes"] = [check_run("late", "FAILURE")]
        contexts(queued)["nodes"] = [check_run("late", None, status="QUEUED")]
        commented["reviewThreads"]["nodes"].append(thread("T_late"))
        for second, blocker in ((failed, "checks failed: late (failure)"), (queued, "checks still running: late"),
                                (commented, "1 unresolved review thread(s)"),
                                (pull_request(state="CLOSED"), "the PR is closed"),
                                (pull_request(isDraft=True), "the PR is a draft"),
                                (pull_request(reviewDecision="CHANGES_REQUESTED"), "a reviewer requested changes"),
                                (pull_request(mergeable="CONFLICTING"), "the PR has a merge conflict")):
            with self.subTest(blocker=blocker):
                self.answer(pull_request(), second=second)
                self.assertIn(f"- blocked: {blocker}", self.gate(code=1).stdout)

    def test_the_second_read_replaces_the_first_one(self):
        first, second = pull_request(), pull_request()
        contexts(first)["nodes"] = [check_run("ci", None, status="IN_PROGRESS")]
        contexts(second)["nodes"] = [check_run("ci", "SUCCESS")]
        second["comments"]["nodes"][1]["body"] = "posted late"
        self.answer(first, second=second)
        out = self.gate(code=0).stdout
        self.assertIn("posted late", out)
        self.assertIn("Seen on this head: ci (success).", out)

    def test_a_merge_conflict_and_an_unknown_merge_state_block(self):
        for mergeable, blocker in (("CONFLICTING", "the PR has a merge conflict"),
                                   ("UNKNOWN", "GitHub has not worked out yet whether the PR merges cleanly")):
            self.answer(pull_request(mergeable=mergeable))
            self.assertIn(f"- blocked: {blocker}", self.gate(code=1).stdout)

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
        result = self.gate(URL, "--manifest", str(manifest), code=1, launch=old / "skills/bmode/bin/launch.sh")
        self.assertIn(f"root={new / 'skills/bmode'}", result.stdout)
        self.assertIn("changed: playbooks/shipping.md", result.stdout)
        self.assertIn("orphaned:", result.stdout)
        for words in ("Fix each file", "superseded by:", "again from the new root", "Apply any new gate", "record --out",
                      "Run the merge gate again."):
            self.assertIn(words, result.stdout.split(RECOVERY)[1])
        self.assertIn("outside of the folders that the check scans", result.stderr)

    def test_output_saved_in_the_run_folder_blocks_the_next_gate_for_any_file_name(self):
        manifest = self.record()
        for name in ("pr7-gate.log", "pr7-gate.txt"):
            with self.subTest(name=name):
                saved = self.run_dir / name
                saved.write_text("/srv/u/.claude/plugins/cache/m/p/1.2.3/x", encoding="utf-8")
                out = self.gate(URL, "--manifest", str(manifest), code=1).stdout
                self.assertIn("- blocked: pinned plugin cache paths found: 1", out)
                self.assertIn(RECOVERY, out)
                saved.unlink()

    def test_review_and_drift_blockers_are_shown_in_one_run(self):
        (self.run_dir / "notes.md").write_text("~/.claude/plugins/cache/m/p/1.2.3/x", encoding="utf-8")
        self.answer(pull_request(isDraft=True))
        out = self.gate(URL, "--scan", str(self.run_dir), code=1).stdout
        self.assertIn("- blocked: the PR is a draft", out)
        self.assertIn("- blocked: pinned plugin cache paths found: 1", out)


class NextStepTests(GateTest):
    AGAIN = "Run the merge gate again."
    FIX = "Fix or answer each finding, resolve its thread, push, and wait for the checks."

    def running(self, **changes):
        pr = pull_request(**changes)
        contexts(pr)["nodes"] = [check_run("ci", None, status="IN_PROGRESS")]
        return pr

    def test_a_merged_or_closed_pr_stops_without_another_run(self):
        for state in ("MERGED", "CLOSED"):
            self.answer(pull_request(state=state))
            self.assertEqual(self.next(), [f"Stop. The PR is {state.lower()}, so there is nothing to merge."])

    def test_a_merged_pr_with_drift_never_says_to_run_the_gate_again(self):
        self.answer(pull_request(state="MERGED"))
        (self.run_dir / "notes.md").write_text("~/.claude/plugins/cache/m/p/1.2.3/x", encoding="utf-8")
        out = self.gate(URL, "--scan", str(self.run_dir), code=1).stdout
        self.assertNotIn("run the merge gate again", out.lower())

    def test_a_draft_stops_and_asks_the_user(self):
        self.answer(pull_request(isDraft=True))
        self.assertEqual(self.next(), ["Stop and ask the user whether the PR is ready.",
                                       "When the PR is no longer a draft, run the merge gate again."])

    def test_running_checks_wait_without_a_push(self):
        self.answer(self.running())
        self.assertEqual(self.next(), ["Wait for the checks to finish.", self.AGAIN])

    def test_a_conflict_updates_the_branch(self):
        for pr in (pull_request(mergeable="CONFLICTING"), self.running(mergeable="CONFLICTING")):
            self.answer(pr)
            self.assertEqual(self.next(), [
                "Update the branch from its base, resolve the conflict, push, and wait for the checks.", self.AGAIN])

    def test_an_unknown_merge_state_runs_again(self):
        self.answer(pull_request(mergeable="UNKNOWN"))
        self.assertEqual(self.next(), [
            "Wait a few seconds for GitHub to work out whether the PR merges cleanly.", self.AGAIN])

    def test_findings_are_fixed_or_answered(self):
        failed, open_thread = pull_request(), pull_request()
        contexts(failed)["nodes"] = [check_run("ci", "FAILURE")]
        open_thread["reviewThreads"]["nodes"].append(thread("T_open"))
        ask = ("Ask the reviewer who requested changes to review again. The request blocks until they approve or someone "
               "dismisses it.")
        for pr, more in ((failed, []), (open_thread, []), (pull_request(reviewDecision="CHANGES_REQUESTED"), [ask])):
            self.answer(pr)
            self.assertEqual(self.next(), [self.FIX, *more, self.AGAIN])

    def test_a_moved_head_runs_again(self):
        self.answer(pull_request(), second=pull_request(headRefOid=MOVED))
        self.assertEqual(self.next(), [self.AGAIN])

    def test_several_blockers_put_the_drift_recovery_first(self):
        pr = self.running(isDraft=True, mergeable="CONFLICTING")
        pr["reviewThreads"]["nodes"].append(thread("T_open"))
        self.answer(pr)
        (self.run_dir / "notes.md").write_text("~/.claude/plugins/cache/m/p/1.2.3/x", encoding="utf-8")
        self.assertEqual(self.next("--scan", str(self.run_dir)), [
            "Follow the recovery steps under the drift check.", "Stop and ask the user whether the PR is ready.",
            "Update the branch from its base, resolve the conflict, push, and wait for the checks.", self.FIX,
            "When the PR is no longer a draft, run the merge gate again."])

    def test_a_check_name_that_reads_like_another_blocker_does_not_change_the_step(self):
        pr = pull_request()
        contexts(pr)["nodes"] = [check_run("the PR is a draft, checks failed: merge conflict", None, status="QUEUED")]
        self.answer(pr)
        self.assertEqual(self.next(), ["Wait for the checks to finish.", self.AGAIN])

    def test_the_recovery_steps_without_a_manifest_end_with_exit_0(self):
        plugin = self.install()
        older = self.tmp / "codex/plugins/cache/josh-skills/byte-stack/0.9.0"
        self.copy_plugin(older)
        (older / "skills/bmode/playbooks/shipping.md").write_text("older\n", encoding="utf-8")
        launch = plugin / "skills/bmode/bin/launch.sh"
        out = self.gate(code=1, launch=launch).stdout
        self.assertNotRegex(out, "(?m)^orphaned:")
        self.gate(code=1, launch=launch)
        command = re.search(r'sh "<bmode directory>/bin/launch\.sh" byte-stack assets record --out <manifest>', out).group()
        manifest = self.run_dir / "manifest.json"
        command = command.replace("<bmode directory>", str(plugin / "skills/bmode")).replace(
            "<manifest>", shlex.quote(str(manifest)))
        result = subprocess.run(shlex.split(command), env=self.env, cwd=self.tmp, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--manifest", out.split(RECOVERY)[1])
        self.gate(URL, "--manifest", str(manifest), code=0, launch=launch)

    def test_a_merge_that_github_blocks_for_a_reason_it_does_not_give_is_a_point_to_confirm(self):
        text = "GitHub reports that a branch rule blocks this merge"
        self.answer(pull_request(mergeStateStatus="BLOCKED"))
        self.assertIn(text, self.gate(code=0).stdout)
        self.answer(pull_request(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED"))
        self.assertNotIn(text, self.gate(code=0).stdout)
        self.answer(pull_request(mergeStateStatus="BLOCKED", reviewDecision="CHANGES_REQUESTED"))
        self.assertNotIn(text, self.gate(code=1).stdout)
        self.answer(pull_request())
        self.assertNotIn(text, self.gate(code=0).stdout)

    def test_a_missing_approval_is_a_point_to_confirm(self):
        self.answer(pull_request(reviewDecision="REVIEW_REQUIRED"))
        self.assertIn("still asks for an approving review", self.gate(code=0).stdout)
        self.answer(pull_request(reviewDecision="APPROVED"))
        self.assertNotIn("still asks for an approving review", self.gate(code=0).stdout)


class RepoReviewCheckTests(GateTest):
    """A repository can add blockers with a program of its own, which runs only with --allow-repo-check."""

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "my repo"
        self.scripts = self.repo / ".byte-stack/scripts"
        self.scripts.mkdir(parents=True)
        self.own = self.scripts / "pr_review_status.sh"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True, env=self.env)

    def write_check(self, body, path=None):
        path = path or self.own
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def answers(self, *blockers, **change):
        reply_text = json.dumps({"schema_version": 1, "head": HEAD, "blockers": list(blockers)} | change)
        self.write_check(f"cat > '{self.tmp}/input.json'\ncat <<'END'\n{reply_text}\nEND")

    def allowed(self, *args, code, cwd=None):
        return self.gate(URL, "--allow-repo-check", *args, code=code, cwd=cwd or self.repo)

    def test_the_repo_check_adds_its_blocker_and_the_output_shows_no_path(self):
        self.answers("wait for the canary")
        below = self.repo / "src"
        below.mkdir()
        for cwd in (self.repo, below):
            result = self.allowed(code=1, cwd=cwd)
            self.assertIn("- blocked: the repo's own check: wait for the canary", result.stdout)
            self.assertNotIn(str(self.tmp), result.stdout.split("== Drift check ==")[0] + result.stderr)
        self.assertEqual(json.loads((self.tmp / "input.json").read_text(encoding="utf-8")),
                         {"schema_version": 1, "pr": 7, "repo": "owner/repo", "head": HEAD})

    def test_the_repo_check_does_not_run_unless_it_is_allowed_and_the_output_says_so(self):
        self.answers("wait for the canary")
        out = self.gate(code=0, cwd=self.repo).stdout
        self.assertIn("The gate did not run it.", out)
        self.assertIn("--allow-repo-check", out)
        self.assertFalse((self.tmp / "input.json").exists())

    def test_the_repo_check_cannot_remove_a_bundled_blocker(self):
        self.answers()
        self.allowed(code=0)
        self.answer(pull_request(isDraft=True))
        self.assertIn("- blocked: the PR is a draft", self.allowed(code=1).stdout)

    def test_without_a_repo_check_nothing_is_said_unless_one_was_allowed(self):
        self.assertNotIn("its own", self.gate(code=0, cwd=self.repo).stdout)
        self.assertEqual(json.loads(self.gate(URL, "--json", code=0, cwd=self.repo).stdout)["repo_check"], "absent")
        self.assertIn("this repository has no check of its own", self.allowed(code=0).stdout)

    def test_a_repo_check_can_run_a_program_beside_it(self):
        helper = json.dumps({"schema_version": 1, "head": HEAD, "blockers": ["from the helper"]})
        self.write_check(f"echo '{helper}'", self.scripts / "helper.sh")
        self.write_check('exec "${0%/*}/helper.sh"')
        self.assertIn("own check: from the helper", self.allowed(code=1).stdout)

    def test_a_repo_check_that_the_gate_cannot_use_is_unknown_with_fixed_text(self):
        def raw(body):
            return lambda: self.write_check(body)

        cases = {
            "fails": raw("echo SECRET >&2; exit 3"), "prints nothing": raw(":"), "not JSON": raw("echo SECRET"),
            "another head": lambda: self.answers("SECRET", head=MOVED),
            "another schema": lambda: self.answers("SECRET", schema_version=2),
            "no blockers": lambda: self.answers(blockers=None),
            "a blocker of two lines": lambda: self.answers("SECRET\nSECRET"),
        }
        for name, prepare in cases.items():
            with self.subTest(name=name):
                prepare()
                result = self.allowed(code=2)
                self.assertIn("- could not run: the repo's own check: ", result.stdout)
                self.assertNotIn("SECRET", result.stdout + result.stderr)
                self.assertNotIn(str(self.tmp), result.stdout.split("== Drift check ==")[0] + result.stderr)

    def test_a_repo_check_that_is_not_one_executable_regular_file_is_unknown(self):
        def not_executable():
            self.own.write_text("#!/bin/sh\n", encoding="utf-8")

        def two_files():
            self.write_check(":")
            self.write_check(":", self.scripts / "pr_review_status.py")

        def symlink():
            self.write_check(":", self.scripts / "other.sh")
            self.own.symlink_to("other.sh")

        for prepare in (not_executable, two_files, symlink):
            with self.subTest(case=prepare.__name__):
                for path in self.scripts.iterdir():
                    path.unlink()
                prepare()
                result = self.allowed(code=2)
                self.assertNotIn(str(self.tmp), result.stdout.split("== Drift check ==")[0] + result.stderr)

    def test_a_repo_check_that_hangs_is_unknown(self):
        self.write_check("exec sleep 10")
        self.env["BYTE_STACK_REPO_CHECK_TIMEOUT"] = "0.2"
        self.assertIn("did not finish in time", self.allowed(code=2).stdout)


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
        only_git = self.tmp / "only git"
        only_git.mkdir()
        for name in ("git", "uname"):  # launch.sh asks uname which program fits this machine
            (only_git / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(only_git)
        for args in ((URL,), ("7",)):
            result = self.gate(*args, code=2)
            self.assertIn("gh did not start", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_missing_git_is_unknown_because_a_repo_check_could_be_missed(self):
        no_git = self.tmp / "no git"
        no_git.mkdir()
        for name in ("cat", "uname", "wc"):
            (no_git / name).symlink_to(shutil.which(name))
        self.env["PATH"] = f"{self.bin}{os.pathsep}{no_git}"
        self.assertIn("could not run: the repo's own check: ", self.gate(code=2).stdout)

    def test_failing_gh_is_unknown_on_either_read_and_its_text_is_not_repeated(self):
        self.env |= {"FAKE_FAIL_FROM": "1", "FAKE_STDERR": "open /home/SECRET/gh/config.yml: permission denied"}
        first = self.gate(code=2)
        self.env["FAKE_FAIL_FROM"] = "2"
        second = self.gate(code=2)
        self.assertIn("gh failed with exit code 1", first.stderr)
        self.assertIn("- could not run: second read of the PR: gh failed with exit code 1", second.stdout)
        self.assertIn("- Stop and report the check that could not run.", second.stdout)
        self.assertIn("No new actionable findings.", second.stdout)
        self.assertNotIn("SECRET", first.stderr + second.stdout + second.stderr)

    def test_a_number_without_repo_says_why_gh_could_not_name_the_repository(self):
        self.env |= {"FAKE_FAIL_FROM": "1", "FAKE_STDERR": "gh: Bad credentials (HTTP 401)"}
        err = self.gate("7", code=2).stderr
        self.assertIn("gh could not name the current repository: pass --repo OWNER/NAME", err)
        self.assertIn("gh is not signed in", err)

    def test_a_check_that_hangs_is_unknown_and_named(self):
        self.env |= {"FAKE_HANG_FROM": "1", "BYTE_STACK_GH_TIMEOUT": "0.2"}
        self.assertIn("the review check could not run: gh did not answer in time", self.gate(code=2).stderr)
        self.env |= {"FAKE_HANG_FROM": "2", "BYTE_STACK_GH_TIMEOUT": "2"}
        self.assertIn("- could not run: second read of the PR: gh did not answer in time", self.gate(code=2).stdout)
        del self.env["FAKE_HANG_FROM"]
        self.env |= {"BYTE_STACK_GH_TIMEOUT": "60", "BYTE_STACK_DRIFT_TIMEOUT": "0.001"}
        self.assertIn("- could not run: drift check: it did not finish in time", self.gate(code=2).stdout)

    @unittest.skipUnless(os.path.exists("/dev/full"), "needs /dev/full")
    def test_output_that_cannot_be_written_is_unknown(self):
        self.calls.write_text("", encoding="utf-8")
        with open("/dev/full", "w") as full:
            result = subprocess.run(["/bin/sh", str(LAUNCH), "byte-stack", "merge-gate", URL], env=self.env, cwd=self.tmp, stdout=full,
                                    stderr=subprocess.PIPE, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr.count("\n"), 1)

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

    WORKFLOW = "bmode/workflows/merge-gate.md"
    MERGING = ("bmode/SKILL.md", "issue-queue/SKILL.md", WORKFLOW, *(f"bmode/playbooks/{name}.md" for name in (
        "shipping", "opening-a-pr", "autopilot-full")))

    def test_no_skill_or_playbook_names_the_review_check_script(self):
        files = [p for p in (ROOT / "plugins").rglob("*.md") if "skills" in p.relative_to(ROOT).parts]
        self.assertGreater(len(files), 50)
        self.assertEqual([str(p.relative_to(ROOT)) for p in files
                          if "pr_review_status" in p.read_text(encoding="utf-8")], [])

    def test_each_file_that_merges_names_the_merge_gate(self):
        for name in self.MERGING:
            self.assertTrue("byte-stack merge-gate" in (SKILLS / name).read_text(encoding="utf-8"), name)

    def test_findings_in_a_review_body_are_handled_also_on_exit_0(self):
        self.assertIn("Fix or answer each finding in them, also on exit 0.",
                      (SKILLS / self.WORKFLOW).read_text(encoding="utf-8"))

    def test_each_file_that_merges_points_to_the_workflow(self):
        for name in self.MERGING:
            if name != self.WORKFLOW:
                self.assertIn("`workflows/merge-gate.md`", (SKILLS / name).read_text(encoding="utf-8"), name)

    def test_the_gate_is_always_the_bundled_command(self):
        for name in self.MERGING:
            self.assertNotIn("resolve scripts merge-gate", (SKILLS / name).read_text(encoding="utf-8"), name)
        self.assertIn('sh "<bmode directory>/bin/launch.sh" byte-stack merge-gate', (SKILLS / "issue-queue/SKILL.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
