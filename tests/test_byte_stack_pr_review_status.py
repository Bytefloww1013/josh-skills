"""Run from any directory with python3 tests/test_byte_stack_pr_review_status.py.

Covers bmode's scripts/pr_review_status.py: what blocks a merge (running or failed checks, requested changes, unresolved
threads, a draft or closed PR, a merge conflict), what it says to do next, what it prints to read (reviews on the head,
comments since the head commit), and its exit codes. A fake `gh` on PATH answers with the PR given in FAKE_PR and records its
arguments. With FAKE_FAIL it prints that text to stderr and fails, and with FAKE_HANG it never answers.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "plugins/byte-stack/skills/bmode/scripts/pr_review_status.py"
HEAD = "a" * 40
OLD = "b" * 40

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CALLS"
[ -n "$FAKE_HANG" ] && exec sleep 10
[ -n "$FAKE_FAIL" ] && { printf '%s\\n' "$FAKE_FAIL" >&2; exit "${FAKE_EXIT:-1}"; }
case "$1 $2" in
  "repo view") echo "owner/current" ;;
  "api graphql") cat "$FAKE_PR" ;;
  *) echo "unexpected gh $*" >&2; exit 1 ;;
esac
"""


def pull_request(**changes):
    pr = {
        "number": 7, "url": "https://github.com/owner/repo/pull/7", "state": "OPEN", "isDraft": False,
        "headRefOid": HEAD, "reviewDecision": None, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-04T10:00:00Z", "statusCheckRollup": {"contexts": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "name": "docs", "status": "COMPLETED", "conclusion": "SKIPPED"},
                {"__typename": "StatusContext", "context": "legacy", "state": "SUCCESS"},
            ]}}}}]},
        "reviews": {"pageInfo": {"hasPreviousPage": False}, "nodes": [
            {"author": {"login": "opencode-agent"}, "state": "COMMENTED", "url": "https://x/r1",
             "submittedAt": "2026-12-04T10:05:00Z", "commit": {"oid": HEAD},
             "body": "<!-- pr-review-skill -->\n<!-- pr-review-skill-run: x -->\nNo new actionable findings."},
            {"author": {"login": "opencode-agent"}, "state": "COMMENTED", "url": "https://x/r0",
             "submittedAt": "2026-12-03T10:05:00Z", "commit": {"oid": OLD}, "body": "Old head finding."},
        ]},
        "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [
            {"id": "T_done", "isResolved": True, "isOutdated": False, "path": "a.py", "line": 3, "originalLine": 3,
             "comments": {"nodes": [{"author": {"login": "bot"}, "body": "fixed already", "url": "https://x/c0"}]}},
        ]},
        "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [
            {"author": {"login": "bot"}, "body": "before the head", "url": "https://x/i0", "createdAt": "2026-12-04T09:00:00Z"},
            {"author": {"login": "bot"}, "body": "after the head", "url": "https://x/i1", "createdAt": "2026-12-04T11:00:00Z"},
        ]},
    }
    for key, value in changes.items():
        pr[key] = value
    return pr


def contexts(pr):
    return pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]


def check_run(name, conclusion="SUCCESS", workflow=None, workflow_id=1, event="push",
              started_at="2026-12-04T10:00:00Z", database_id=1, app="github-actions", status="COMPLETED",
              workflow_run_id=None):
    suite = {"app": {"slug": app}}
    if workflow is not None:
        suite["workflowRun"] = {
            "databaseId": database_id if workflow_run_id is None else workflow_run_id,
            "event": event,
            "workflow": {"id": workflow_id},
        }
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "startedAt": started_at, "databaseId": database_id, "checkSuite": suite}


def thread(thread_id, outdated=False, line=12):
    return {"id": thread_id, "isResolved": False, "isOutdated": outdated, "path": "src/x.py", "line": line,
            "originalLine": 12, "comments": {"nodes": [
                {"author": {"login": "opencode-agent"}, "body": "<!-- m -->\nNull deref when x is empty.\nMore.",
                 "url": "https://x/c1"}]}}


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
        self.calls = self.tmp / "calls"
        self.env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_PR": str(self.tmp / "pr.json"), "FAKE_CALLS": str(self.calls)}
        for name in ("FAKE_FAIL", "FAKE_EXIT", "FAKE_HANG", "BYTE_STACK_GH_TIMEOUT"):
            self.env.pop(name, None)

    def run_status(self, pr, *args, code=None):
        reply = {"data": {"repository": {"pullRequest": pr}}}
        (self.tmp / "pr.json").write_text(json.dumps(reply), encoding="utf-8")
        argv = args or ("https://github.com/owner/repo/pull/7",)
        result = subprocess.run([sys.executable, "-I", str(SCRIPT), *argv], env=self.env, capture_output=True,
                                text=True)
        if code is not None:
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def report(self, pr):
        return json.loads(self.run_status(pr, "https://github.com/owner/repo/pull/7", "--json").stdout)


class ClearTests(StatusTest):
    def test_clean_pr_is_clear_and_prints_the_head_review_without_markers(self):
        out = self.run_status(pull_request(), code=0).stdout
        self.assertIn("CLEAR", out)
        self.assertIn("No new actionable findings.", out)
        self.assertNotIn("pr-review-skill", out)

    def test_reviews_on_older_heads_are_left_out(self):
        report = self.report(pull_request())
        self.assertEqual([r["url"] for r in report["reviews_on_head"]], ["https://x/r1"])

    def test_only_comments_since_the_head_commit_are_listed(self):
        report = self.report(pull_request())
        self.assertEqual([c["body"] for c in report["comments_since_head"]], ["after the head"])

    def test_resolved_threads_do_not_block(self):
        self.assertEqual(self.report(pull_request())["threads"], [])

    def test_no_checks_at_all_is_clear(self):
        pr = pull_request()
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        self.run_status(pr, code=0)

    def test_an_answer_without_the_merge_state_is_clear(self):
        pr = pull_request()
        del pr["mergeable"], pr["mergeStateStatus"]
        self.run_status(pr, code=0)

    def test_many_old_comments_are_clear(self):
        pr = pull_request()
        pr["comments"]["pageInfo"]["hasPreviousPage"] = True
        self.assertIn("after the head", self.run_status(pr, code=0).stdout)

    def test_a_character_the_output_encoding_lacks_does_not_fail(self):
        pr = pull_request()
        pr["comments"]["nodes"][1]["body"] = "caf\u00e9 \ud83d"
        (self.tmp / "pr.json").write_text(json.dumps({"data": {"repository": {"pullRequest": pr}}}), encoding="utf-8")
        result = subprocess.run([sys.executable, str(SCRIPT), "https://github.com/owner/repo/pull/7"],
                                env={**self.env, "PYTHONIOENCODING": "ascii"}, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class BlockerTests(StatusTest):
    def assert_blocked(self, pr, text):
        result = self.run_status(pr, code=1)
        self.assertIn("BLOCKED", result.stdout)
        self.assertIn(text, result.stdout)
        return result.stdout

    def test_unresolved_thread_blocks_and_names_its_id_and_place(self):
        pr = pull_request()
        pr["reviewThreads"]["nodes"].append(thread("T_open"))
        out = self.assert_blocked(pr, "1 unresolved review thread(s)")
        self.assertIn("src/x.py:12 by opencode-agent: Null deref when x is empty.", out)
        self.assertIn("thread T_open", out)

    def test_outdated_unresolved_thread_still_blocks(self):
        pr = pull_request()
        pr["reviewThreads"]["nodes"].append(thread("T_old", outdated=True, line=None))
        out = self.assert_blocked(pr, "1 unresolved review thread(s)")
        self.assertIn("src/x.py:12 (outdated)", out)

    def test_running_check_blocks(self):
        for node in ({"__typename": "CheckRun", "name": "OpenCode PR review", "status": "IN_PROGRESS", "conclusion": None},
                     {"__typename": "CheckRun", "name": "OpenCode PR review", "status": "QUEUED", "conclusion": None},
                     {"__typename": "StatusContext", "context": "OpenCode PR review", "state": "PENDING"}):
            with self.subTest(node=node):
                pr = pull_request()
                contexts(pr)["nodes"].append(node)
                self.assert_blocked(pr, "checks still running: OpenCode PR review")

    def test_failed_check_blocks(self):
        for conclusion in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
            with self.subTest(conclusion=conclusion):
                pr = pull_request()
                contexts(pr)["nodes"].append(
                    {"__typename": "CheckRun", "name": "review", "status": "COMPLETED", "conclusion": conclusion})
                self.assert_blocked(pr, f"checks failed: review ({conclusion.lower()})")

    def test_failed_status_context_blocks(self):
        pr = pull_request()
        contexts(pr)["nodes"].append({"__typename": "StatusContext", "context": "deploy", "state": "ERROR"})
        self.assert_blocked(pr, "checks failed: deploy (error)")

    def test_requested_changes_block(self):
        self.assert_blocked(pull_request(reviewDecision="CHANGES_REQUESTED"), "a reviewer requested changes")

    def test_a_change_request_blocks_when_no_branch_rule_makes_github_decide(self):
        for state, blocked in (("CHANGES_REQUESTED", True), ("APPROVED", False), ("DISMISSED", False)):
            with self.subTest(state=state):
                pr = pull_request()
                pr["latestOpinionatedReviews"]["nodes"] = [
                    {"state": "APPROVED", "url": "https://x/1", "author": {"login": "ann"}},
                    {"state": state, "url": "https://x/2", "author": {"login": "bob"}},
                    {"state": state, "url": "https://x/3", "author": None}]
                report = self.report(pr)
                self.assertEqual(report["blockers"], [
                    "a reviewer requested changes: bob (https://x/2), ghost (https://x/3)"] if blocked else [])
                shown = self.run_status(pr, code=int(blocked)).stdout
                for step in ("Fix or answer each finding", "Ask the reviewer who requested changes to review again"):
                    self.assertEqual(step in shown, blocked)

    def test_draft_and_closed_prs_block(self):
        self.assert_blocked(pull_request(isDraft=True), "the PR is a draft")
        self.assert_blocked(pull_request(state="MERGED"), "the PR is merged")

    def test_merge_conflict_blocks(self):
        self.assert_blocked(pull_request(mergeable="CONFLICTING"), "the PR has a merge conflict")

    def test_a_branch_that_must_be_updated_first_blocks(self):
        pr = pull_request(mergeStateStatus="BEHIND")
        self.assert_blocked(pr, "the branch is behind its base")
        self.assertIn("Update the branch from its base, push, and wait", self.run_status(pr, code=1).stdout)
        self.assertEqual(self.report(pull_request(state="MERGED", mergeStateStatus="BEHIND"))["blockers"], ["the PR is merged"])

    def test_merge_state_that_github_has_not_worked_out_blocks(self):
        self.assert_blocked(pull_request(mergeable="UNKNOWN"), "has not worked out yet whether the PR merges cleanly")

    def test_merge_state_of_a_merged_pr_adds_no_blocker(self):
        for mergeable in ("UNKNOWN", "CONFLICTING"):
            report = self.report(pull_request(state="MERGED", mergeable=mergeable))
            self.assertEqual(report["blockers"], ["the PR is merged"])

    def test_the_next_step_fits_the_blocker(self):
        running = pull_request()
        contexts(running)["nodes"] = [check_run("ci", None, status="IN_PROGRESS")]
        for pr, step, again in ((pull_request(state="CLOSED"), "Stop. The PR is closed", False),
                                (running, "Wait for the checks to finish.", True),
                                (pull_request(reviewDecision="CHANGES_REQUESTED"), "Fix or answer each finding", True)):
            with self.subTest(step=step):
                out = self.run_status(pr, code=1).stdout.split("Next:")[1]
                self.assertIn(step, out)
                self.assertEqual("Run this check again." in out, again)
                self.assertEqual("push" in out, "Fix" in step)

    def test_every_blocker_is_listed(self):
        pr = pull_request(reviewDecision="CHANGES_REQUESTED")
        pr["reviewThreads"]["nodes"] += [thread("T1"), thread("T2")]
        report = self.report(pr)
        self.assertFalse(report["clear"])
        self.assertEqual(report["blockers"], ["a reviewer requested changes", "2 unresolved review thread(s)"])


class CheckRunRollupTests(StatusTest):
    def test_newer_passing_run_replaces_older_failure(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "FAILURE", workflow="review", started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:05:00Z", database_id=2),
        ]
        out = self.run_status(pr, code=0).stdout
        self.assertIn("CLEAR", out)
        self.assertNotIn("checks failed", out)

    def test_newer_failing_run_replaces_older_pass(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("review", "FAILURE", workflow="review", started_at="2026-12-04T10:05:00Z", database_id=2),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: review (failure)", out)

    def test_newer_running_run_replaces_older_result(self):
        for older in ("SUCCESS", "FAILURE"):
            with self.subTest(older=older):
                pr = pull_request()
                contexts(pr)["nodes"] += [
                    check_run("review", older, workflow="review", started_at="2026-12-04T10:01:00Z", database_id=1),
                    check_run("review", None, workflow="review", started_at="2026-12-04T10:05:00Z", database_id=2,
                              status="IN_PROGRESS"),
                ]
                out = self.run_status(pr, code=1).stdout
                self.assertIn("checks still running: review", out)
                self.assertNotIn("checks failed", out)

    def test_newer_queued_run_without_start_time_blocks(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("review", None, workflow="review", started_at=None, database_id=2, status="QUEUED"),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks still running: review", out)

    def test_same_check_name_in_different_workflows_is_kept(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("verify", "FAILURE", workflow="lint", workflow_id=1, started_at="2026-12-04T10:01:00Z",
                      database_id=1),
            check_run("verify", "SUCCESS", workflow="test", workflow_id=2, started_at="2026-12-04T10:05:00Z",
                      database_id=2),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: verify (failure)", out)

    def test_falls_back_to_app_slug_when_there_is_no_workflow(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("verify", "FAILURE", app="lint-app", started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("verify", "SUCCESS", app="lint-app", started_at="2026-12-04T10:05:00Z", database_id=2),
        ]
        self.run_status(pr, code=0)

    def test_actions_run_without_workflow_run_is_never_deduplicated(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("verify", "FAILURE", started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("verify", "SUCCESS", started_at="2026-12-04T10:05:00Z", database_id=2),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: verify (failure)", out)

    def test_missing_and_null_fields_still_classify(self):
        pr = pull_request()
        no_suite = {"__typename": "CheckRun", "name": "deploy", "status": "COMPLETED", "conclusion": "FAILURE",
                    "startedAt": None, "databaseId": None, "checkSuite": None}
        no_workflow = check_run("lint", "FAILURE", workflow="lint", started_at="2026-12-04T10:01:00Z")
        no_workflow["checkSuite"]["workflowRun"] = None
        contexts(pr)["nodes"] += [no_suite, no_workflow]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: deploy (failure), lint (failure)", out)

    def test_later_database_id_breaks_a_start_time_tie(self):
        for older, newer, code in (("SUCCESS", "FAILURE", 1), ("FAILURE", "SUCCESS", 0)):
            with self.subTest(older=older, newer=newer):
                pr = pull_request()
                started = "2026-12-04T10:01:00Z"
                contexts(pr)["nodes"] += [
                    check_run("review", older, workflow="review", started_at=started, database_id=1),
                    check_run("review", newer, workflow="review", started_at=started, database_id=2),
                ]
                self.run_status(pr, code=code)

    def test_higher_database_id_listed_first_still_wins(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:05:00Z", database_id=2),
            check_run("review", "FAILURE", workflow="review", started_at="2026-12-04T10:01:00Z", database_id=1),
        ]
        out = self.run_status(pr, code=0).stdout
        self.assertIn("CLEAR", out)

    def test_skipped_run_does_not_replace_earlier_run(self):
        for older, status, expected in (("FAILURE", "COMPLETED", "checks failed: review (failure)"),
                                        (None, "IN_PROGRESS", "checks still running: review")):
            with self.subTest(older=older, status=status):
                pr = pull_request()
                contexts(pr)["nodes"] += [
                    check_run("review", older, workflow="review", started_at="2026-12-04T10:01:00Z",
                              database_id=1, status=status),
                    check_run("review", "SKIPPED", workflow="review", started_at="2026-12-04T10:05:00Z",
                              database_id=2),
                ]
                out = self.run_status(pr, code=1).stdout
                self.assertIn(expected, out)

    def test_push_run_does_not_replace_pull_request_run(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "FAILURE", workflow="review", event="pull_request",
                      started_at="2026-12-04T10:01:00Z", database_id=1),
            check_run("review", "SUCCESS", workflow="review", event="push",
                      started_at="2026-12-04T10:05:00Z", database_id=2),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: review (failure)", out)

    def test_sibling_runs_with_one_name_in_an_attempt_all_count(self):
        pr = pull_request()
        contexts(pr)["nodes"] += [
            check_run("review", "FAILURE", workflow="review", started_at="2026-12-04T10:01:00Z",
                      database_id=1, workflow_run_id=10),
            check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:02:00Z",
                      database_id=2, workflow_run_id=10),
        ]
        out = self.run_status(pr, code=1).stdout
        self.assertIn("checks failed: review (failure)", out)

    def test_null_check_suite_or_database_id_is_never_deduplicated(self):
        for missing in ("check_suite", "database_id"):
            with self.subTest(missing=missing):
                pr = pull_request()
                failing = check_run("review", "FAILURE", workflow="review", started_at="2026-12-04T10:01:00Z",
                                    database_id=1 if missing == "check_suite" else None)
                passing = check_run("review", "SUCCESS", workflow="review", started_at="2026-12-04T10:05:00Z",
                                    database_id=2 if missing == "check_suite" else None)
                if missing == "check_suite":
                    failing["checkSuite"] = None
                    passing["checkSuite"] = None
                contexts(pr)["nodes"] += [failing, passing]
                out = self.run_status(pr, code=1).stdout
                self.assertIn("checks failed: review (failure)", out)


class ErrorTests(StatusTest):
    def test_more_threads_than_one_query_returns_is_an_error(self):
        for connection in ("reviewThreads", "latestOpinionatedReviews"):
            pr = pull_request()
            pr[connection]["pageInfo"]["hasNextPage"] = True
            self.assertIn("more checks, reviews or threads", self.run_status(pr, code=2).stderr)

    def test_cut_comments_are_an_error_when_the_oldest_one_is_not_older_than_the_head(self):
        for created in ("2026-12-04T10:00:00Z", "2026-12-04T10:00:01Z"):
            with self.subTest(created=created):
                pr = pull_request()
                pr["comments"]["pageInfo"]["hasPreviousPage"] = True
                pr["comments"]["nodes"][0]["createdAt"] = created
                self.assertIn("more comments", self.run_status(pr, code=2).stderr)

    def test_bad_argument_is_an_error_and_calls_nothing(self):
        for arg in ("SECRET", "", "0", "\u00b2", "9" * 5000, "https://github.com/owner/SECRET/issues/7", "7; rm -rf SECRET"):
            with self.subTest(arg=arg[:60]):
                err = self.run_status(pull_request(), arg, code=2).stderr
                self.assertIn("expected a PR number", err)
                self.assertNotIn("SECRET", err)
        self.assertFalse(self.calls.exists())

    def test_bad_repo_or_option_is_an_error_and_is_not_repeated(self):
        err = self.run_status(pull_request(), "7", "--repo", "SECRET", code=2).stderr
        self.assertIn("expected --repo OWNER/NAME", err)
        self.assertNotIn("SECRET", err)
        self.assertNotIn("SECRET", self.run_status(pull_request(), "7", "--SECRET", code=2).stderr)

    def test_gh_failure_names_the_cause_and_never_repeats_what_gh_said(self):
        cases = (
            ("To get started with GitHub CLI, please run:  gh auth login", 4, "not signed in"),
            ("gh: Bad credentials (HTTP 401)", 1, "not signed in"),
            ("gh: API rate limit exceeded for user ID 1. (HTTP 403)", 1, "rate limit"),
            ("You have exceeded a secondary rate limit", 1, "rate limit"),
            ("GraphQL: Could not resolve to a Repository with the name 'SECRET/x'. (repository)", 1, "did not find"),
            ("gh: Resource not accessible by personal access token (HTTP 403)", 1, "did not find"),
            ("error connecting to api.github.com\ncheck your internet connection", 1, "could not reach GitHub"),
            ("Post \"https://api.github.com/graphql\": dial tcp: lookup SECRET: no such host", 1, "could not reach GitHub"),
            ("open /home/SECRET/.config/gh/config.yml: permission denied", 3, "gh failed with exit code 3"),
        )
        for said, code, expected in cases:
            with self.subTest(said=said):
                self.env |= {"FAKE_FAIL": f"{said} SECRET", "FAKE_EXIT": str(code)}
                result = self.run_status(pull_request(), code=2)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("SECRET", result.stdout + result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1)

    def test_gh_that_does_not_answer_is_an_error(self):
        self.env |= {"FAKE_HANG": "1", "BYTE_STACK_GH_TIMEOUT": "0.2"}
        self.assertIn("gh did not answer in time", self.run_status(pull_request(), code=2).stderr)

    def test_an_unusable_time_limit_falls_back_to_the_default(self):
        for value in ("", "x", "0", "-1", "nan", "inf", "1e300"):
            with self.subTest(value=value):
                self.env["BYTE_STACK_GH_TIMEOUT"] = value
                self.run_status(pull_request(), code=0)

    def test_missing_gh_is_an_error(self):
        self.env["PATH"] = str(self.tmp / "empty")
        self.assertIn("gh did not start", self.run_status(pull_request(), code=2).stderr)

    def test_a_malformed_answer_is_an_error(self):
        for pr in ({}, [], pull_request(commits=None), pull_request(comments={"nodes": []})):
            with self.subTest(pr=str(pr)[:40]):
                self.assertEqual(self.run_status(pr, code=2).stdout, "")

    def test_missing_pr_is_an_error(self):
        self.assertIn("did not find", self.run_status(None, code=2).stderr)


class TargetTests(StatusTest):
    def test_number_uses_the_current_checkout_repo(self):
        self.run_status(pull_request(), "7", code=0)
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("repo view", calls)
        self.assertIn("-f owner=owner -f name=current -F number=7", calls)

    def test_number_without_a_repo_gh_can_name_says_to_pass_repo_and_why(self):
        self.env |= {"FAKE_FAIL": "please run:  gh auth login", "FAKE_EXIT": "4"}
        err = self.run_status(pull_request(), "7", code=2).stderr
        self.assertIn("gh could not name the current repository: pass --repo OWNER/NAME", err)
        self.assertIn("not signed in", err)

    def test_number_with_repo_skips_the_lookup(self):
        self.run_status(pull_request(), "7", "--repo", "acme/tool", code=0)
        calls = self.calls.read_text(encoding="utf-8")
        self.assertNotIn("repo view", calls)
        self.assertIn("-f owner=acme -f name=tool -F number=7", calls)


if __name__ == "__main__":
    unittest.main()
