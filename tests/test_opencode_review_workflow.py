"""Run from any directory with python3 tests/test_opencode_review_workflow.py.

Covers the route step of .github/workflows/opencode-review.yml: which PRs it skips, which tier the labels and diff size
pick, and what it writes for the later steps. The test runs the step's own Python, taken from the workflow file, with a
fake `gh` on PATH that answers the linked-issue query.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/opencode-review.yml"


def route_script():
    """Return the `run:` block of the step with `id: route`, dedented."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "id: route")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip())
    block = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line)
    return textwrap.dedent("\n".join(block)) + "\n"


def pull_request_event(labels=(), additions=10, deletions=5, changed_files=2, draft=False, fork=False,
                       user_type="User", association="OWNER"):
    return {
        "repository": {"full_name": "owner/repo"},
        "pull_request": {
            "number": 7,
            "draft": draft,
            "head": {"repo": {"full_name": "someone/repo" if fork else "owner/repo"}},
            "user": {"type": user_type},
            "author_association": association,
            "labels": [{"name": name} for name in labels],
            "additions": additions,
            "deletions": deletions,
            "changed_files": changed_files,
        },
    }


class RouteStepTest(unittest.TestCase):
    """Runs the route step as GitHub Actions does: a Python file with the event, output and summary files."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.script = self.tmp / "route.py"
        self.script.write_text(route_script(), encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.gh_calls = self.tmp / "gh_calls"

    def fake_gh(self, issues):
        """Install a `gh` that records its arguments and returns these {number: [labels]} as closing issues."""
        nodes = [{"number": n, "labels": {"nodes": [{"name": l} for l in labels]}} for n, labels in issues.items()]
        reply = {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": nodes}}}}}
        gh = self.bin / "gh"
        gh.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {self.gh_calls}\ncat <<'JSON'\n{json.dumps(reply)}\nJSON\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)

    def run_route(self, event, issues=None):
        """Run the step once with fresh output files, as each Actions step gets."""
        self.fake_gh(issues or {})
        self.gh_calls.unlink(missing_ok=True)
        run_dir = Path(tempfile.mkdtemp(dir=self.tmp))
        event_path = run_dir / "event.json"
        event_path.write_text(json.dumps(event), encoding="utf-8")
        output = run_dir / "output"
        summary = run_dir / "summary"
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "LARGE_DIFF_LINES": "500",
            "LARGE_DIFF_FILES": "20",
        }
        result = subprocess.run([sys.executable, str(self.script)], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log = result.stdout
        self.summary = summary.read_text(encoding="utf-8")
        return output.read_text(encoding="utf-8")

    def assert_start(self, event, issues, start):
        self.assertEqual(self.run_route(event, issues), f"start={start}\n")


class TierTests(RouteStepTest):
    def test_one_way_door_on_the_linked_issue_starts_at_complex(self):
        self.assert_start(pull_request_event(), {3: ["one-way-door", "enhancement"]}, "complex")
        self.assertIn("one-way-door label", self.log)

    def test_one_way_door_wins_over_two_way_door(self):
        self.assert_start(pull_request_event(), {3: ["two-way-door"], 4: ["one-way-door"]}, "complex")

    def test_one_way_door_on_the_pr_itself_counts(self):
        self.assert_start(pull_request_event(labels=["one-way-door"]), {}, "complex")

    def test_two_way_door_starts_at_default(self):
        self.assert_start(pull_request_event(), {3: ["two-way-door"]}, "default")

    def test_no_linked_issue_starts_at_default(self):
        self.assert_start(pull_request_event(), {}, "default")
        self.assertIn("no routing label", self.log)

    def test_large_refactor_or_feature_starts_at_complex(self):
        for label in ("refactor", "feature", "enhancement"):
            with self.subTest(label=label):
                self.assert_start(pull_request_event(additions=400, deletions=101), {3: [label]}, "complex")
                self.assert_start(pull_request_event(changed_files=21), {3: [label]}, "complex")

    def test_two_way_door_wins_over_a_large_feature(self):
        self.assert_start(pull_request_event(additions=900), {3: ["two-way-door", "enhancement"]}, "default")

    def test_refactor_at_the_threshold_starts_at_default(self):
        self.assert_start(pull_request_event(additions=500, deletions=0, changed_files=20), {3: ["refactor"]}, "default")

    def test_large_diff_without_a_size_label_starts_at_default(self):
        self.assert_start(pull_request_event(additions=5000, changed_files=90), {3: ["two-way-door"]}, "default")

    def test_query_names_the_pull_request(self):
        self.run_route(pull_request_event(), {})
        args = self.gh_calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(args[:3], ["api", "graphql", "-f"])
        for arg in ("owner=owner", "name=repo", "number=7"):
            self.assertIn(arg, args)

    def test_summary_names_the_issue_labels_and_tier(self):
        self.run_route(pull_request_event(labels=["docs"]), {3: ["two-way-door"]})
        self.assertIn("#3 ['two-way-door']", self.summary)
        self.assertIn("PR labels: ['docs']", self.summary)
        self.assertIn("Start tier: default (two-way-door label)", self.summary)


class SkipTests(RouteStepTest):
    def assert_skipped(self, event, reason):
        self.assert_start(event, {3: ["one-way-door"]}, "skip")
        self.assertIn(reason, self.log)
        self.assertFalse(self.gh_calls.exists(), "a skipped PR must not query GitHub")

    def test_draft_is_skipped(self):
        self.assert_skipped(pull_request_event(draft=True), "draft PR")

    def test_fork_is_skipped(self):
        self.assert_skipped(pull_request_event(fork=True), "fork")

    def test_deleted_fork_is_skipped(self):
        event = pull_request_event()
        event["pull_request"]["head"]["repo"] = None
        self.assert_skipped(event, "fork")

    def test_bot_is_skipped(self):
        self.assert_skipped(pull_request_event(user_type="Bot"), "bot")

    def test_untrusted_author_is_skipped(self):
        for association in ("CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "NONE"):
            with self.subTest(association=association):
                self.assert_skipped(pull_request_event(association=association), association)

    def test_trusted_authors_are_reviewed(self):
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            with self.subTest(association=association):
                self.assert_start(pull_request_event(association=association), {}, "default")


class FailureTests(RouteStepTest):
    def test_failed_query_fails_the_step(self):
        gh = self.bin / "gh"
        gh.write_text("#!/bin/sh\necho 'HTTP 401' >&2\nexit 1\n", encoding="utf-8")
        gh.chmod(0o755)
        event_path = self.tmp / "event.json"
        event_path.write_text(json.dumps(pull_request_event()), encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_OUTPUT": str(self.tmp / "output"),
            "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
            "LARGE_DIFF_LINES": "500",
            "LARGE_DIFF_FILES": "20",
        }
        result = subprocess.run([sys.executable, str(self.script)], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.tmp / "output").exists(), "a failed route must not pick a tier")


if __name__ == "__main__":
    unittest.main()
