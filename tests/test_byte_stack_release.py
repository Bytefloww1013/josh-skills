"""Run from any directory with python3 tests/test_byte_stack_release.py.

Covers .github/scripts/byte_stack_release.py in temporary git repositories with no network and no gh: the bump
rules, the plugins/byte-stack/ path filter, the PR number rule, tag repair and bootstrap, the release branch the
prepare step builds, the changelog exit codes, and the diff guard with hostile neighbours of the allowed diff.
"""
import contextlib
import importlib.util
import io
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
SCRIPT = ROOT / ".github/scripts/byte_stack_release.py"
UPDATER = ROOT / "plugins/byte-stack/scripts/update_changelog.py"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}
CHANGELOG_1_0_0 = (
    "# Changelog\n\nEach version lists user-visible changes to Byte Stack, newest first.\n\n"
    "## 1.0.0\n\n- Start the changelog. <!-- #1 -->\n"
)


def load_script():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("byte_stack_release_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_script()


def manifest(version, **extra):
    data = {"name": "byte-stack"}
    if version is not None:
        data["version"] = version
    data.update({"description": "Playbooks.", "repository": "https://example.invalid/repo"}, **extra)
    return json.dumps(data, indent=2) + "\n"


class RepoCase(unittest.TestCase):
    """A temporary repository with byte-stack manifests at 1.0.0, the real updater and a 1.0.0 changelog."""

    def setUp(self):
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "--quiet", "-b", "main")
        for path in release.MANIFESTS:
            self.write(path, manifest("1.0.0"))
        self.write(release.CHANGELOG, CHANGELOG_1_0_0)
        (self.repo / release.UPDATER).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(UPDATER, self.repo / release.UPDATER)
        self.write("README.md", "repo\n")
        self.v1 = self.commit("feat(byte-stack): start at 1.0.0 (#1)")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, subject, files=None, body=""):
        for path, text in (files or {}).items():
            self.write(path, text)
        self.git("add", "-A")
        message = subject + ("\n\n" + body if body else "")
        self.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def change(self, subject, path="plugins/byte-stack/README.md", body=""):
        target = self.repo / path
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        return self.commit(subject, {path: old + subject + "\n"}, body)

    def head(self):
        return self.git("rev-parse", "HEAD")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = release.main(["--root", str(self.repo), *argv])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class BumpRuleTests(unittest.TestCase):
    def test_levels(self):
        cases = [
            ("feat: add a thing (#2)", "", "minor"),
            ("feat(bmode): add a thing (#2)", "", "minor"),
            ("fix(bmode): repair a thing (#2)", "", "patch"),
            ("docs: reword (#2)", "", "patch"),
            ("refactor!: drop an option (#2)", "", "major"),
            ("feat(api)!: rename the command (#2)", "", "major"),
            ("fix: repair (#2)", "Body.\n\nBREAKING CHANGE: the flag is gone.", "major"),
            ("fix: repair (#2)", "BREAKING-CHANGE: the flag is gone.", "major"),
            ("Update the docs (#2)", "", "patch"),
        ]
        for subject, body, level in cases:
            with self.subTest(subject=subject, body=body):
                self.assertEqual(release.bump_level(subject, body), level)

    def test_breaking_change_counts_only_as_a_footer_line(self):
        self.assertEqual(release.bump_level("fix: mention BREAKING CHANGE: in text (#2)", ""), "patch")
        self.assertEqual(release.bump_level("fix: x (#2)", "We avoided a BREAKING CHANGE: none here."), "patch")
        self.assertEqual(release.bump_level("feat: x (#2)", "breaking change: lower case"), "minor")

    def test_bump_and_next_version(self):
        self.assertEqual(release.bump("1.9.9", "major"), "2.0.0")
        self.assertEqual(release.bump("1.9.9", "minor"), "1.10.0")
        self.assertEqual(release.bump("1.9.9", "patch"), "1.9.10")
        self.assertTrue(release.is_next_version("1.0.0", "1.1.0"))
        self.assertFalse(release.is_next_version("1.0.0", "1.1.1"))
        self.assertEqual(release.highest_level(["patch", "major", "minor"]), "major")

    def test_pr_number_needs_a_trailing_suffix(self):
        self.assertEqual(release.pr_number("feat: x (#12)"), 12)
        self.assertIsNone(release.pr_number("feat: x (#12) and more"))
        self.assertIsNone(release.pr_number("feat: x #12"))
        self.assertIsNone(release.pr_number("feat: x (#0)"))


class PlanTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.git("tag", "byte-stack-v1.0.0", self.v1)

    def test_nothing_to_release(self):
        self.assertIsNone(release.plan_release(self.repo, self.head()))

    def test_fix_then_feat_gives_minor(self):
        self.change("fix(bmode): repair (#2)")
        self.change("feat(bmode): add (#3)")
        plan = release.plan_release(self.repo, self.head())
        self.assertEqual((plan["current"], plan["next"], plan["level"]), ("1.0.0", "1.1.0", "minor"))
        self.assertEqual([entry["pr"] for entry in plan["commits"]], [2, 3])

    def test_breaking_footer_gives_major(self):
        self.change("fix(bmode): repair (#2)", body="BREAKING CHANGE: the flag is gone.")
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "2.0.0")

    def test_path_filter_ignores_other_paths_and_neighbour_directories(self):
        self.change("feat: root docs (#2)", path="README.md")
        self.change("feat: neighbour plugin (#3)", path="plugins/byte-stack-extra/README.md")
        self.change("feat: other plugin (#4)", path="plugins/arch-skills/README.md")
        self.assertIsNone(release.plan_release(self.repo, self.head()))
        self.change("fix: in the plugin (#5)")
        plan = release.plan_release(self.repo, self.head())
        self.assertEqual(([entry["pr"] for entry in plan["commits"]], plan["next"]), ([5], "1.0.1"))

    def test_commit_without_pr_number_fails_loudly(self):
        sha = self.change("fix: direct push")
        with self.assertRaises(release.ReleaseError) as ctx:
            release.plan_release(self.repo, self.head())
        self.assertIn(sha, str(ctx.exception))
        self.assertNotIn("direct push", str(ctx.exception))

    def test_newest_tag_is_highest_semver_not_latest(self):
        for path in release.MANIFESTS:
            self.write(path, manifest("1.10.0"))
        v110 = self.commit("chore(release): byte-stack 1.10.0 (#9)")
        self.git("tag", "byte-stack-v1.10.0", v110)
        self.git("tag", "byte-stack-v1.9.0", self.v1)
        self.git("tag", "byte-stack-vnot-semver", self.v1)
        self.assertEqual(release.newest_tag(self.repo), ("1.10.0", "byte-stack-v1.10.0"))
        self.change("fix: x (#10)")
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "1.10.1")

    def test_manifest_and_tag_mismatch_fails(self):
        for path in release.MANIFESTS:
            self.write(path, manifest("1.1.0"))
        self.commit("chore: hand bump (#2)")
        with self.assertRaises(release.ReleaseError):
            release.plan_release(self.repo, self.head())

    def test_manifests_must_share_one_version(self):
        self.commit("fix: drift (#2)", {release.MANIFESTS[1]: manifest("1.0.1")})
        with self.assertRaises(release.ReleaseError):
            release.plan_release(self.repo, self.head())


class TagRepairTests(RepoCase):
    def test_bootstrap_tags_the_commit_that_set_the_version(self):
        self.change("fix: later plugin change (#2)")
        self.commit("docs: reword manifest description (#3)", {release.MANIFESTS[0]: manifest("1.0.0", keywords=["x"])})
        self.assertEqual(release.tag_repair_target(self.repo, self.head()), ("1.0.0", self.v1))

    def test_version_set_across_commits_tags_the_commit_that_completed_it(self):
        self.write(release.MANIFESTS[0], manifest(None))
        self.commit("chore: drop claude version (#2)")
        self.change("fix: unrelated (#3)")
        done = self.commit("feat: version every manifest (#4)", {release.MANIFESTS[0]: manifest("1.0.0")})
        self.assertEqual(release.tag_repair_target(self.repo, self.head()), ("1.0.0", done))

    def test_cli_is_idempotent(self):
        head = self.head()
        code, out, _ = self.run_cli("tag-repair", "--head", head)
        self.assertEqual(code, 0)
        self.assertIn("tagged=true", out)
        self.assertEqual(self.git("rev-list", "-n", "1", "byte-stack-v1.0.0"), self.v1)
        code, out, _ = self.run_cli("tag-repair", "--head", head)
        self.assertEqual(code, 0)
        self.assertIn("tagged=false", out)

    def test_newest_tag_above_manifest_fails(self):
        self.git("tag", "byte-stack-v1.2.0", self.v1)
        code, _, err = self.run_cli("tag-repair", "--head", self.head())
        self.assertEqual(code, 1)
        self.assertIn("above the manifest version", err)

    def test_repairs_a_missing_tag_after_a_merged_bump(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        bump = self.commit(
            "chore(release): byte-stack 1.1.0 (#3)",
            {path: manifest("1.1.0") for path in release.MANIFESTS},
        )
        self.assertEqual(release.tag_repair_target(self.repo, self.head()), ("1.1.0", bump))


class PrepareTests(RepoCase):
    def setUp(self):
        super().setUp()
        self.git("tag", "byte-stack-v1.0.0", self.v1)

    def test_builds_release_branch_that_passes_the_guard(self):
        self.change("fix(bmode): repair the resolver (#2)")
        self.change("feat(bmode): add the expand command (#3)")
        base = self.head()
        code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("release=true", out)
        self.assertIn("version=1.1.0", out)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD"), release.RELEASE_BRANCH)
        head = self.head()
        self.assertEqual(self.git("rev-parse", "HEAD^"), base)
        self.assertEqual(release.shared_version(self.repo, head), "1.1.0")
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assertTrue(
            changelog.endswith(
                "## 1.1.0\n\n- Add the expand command. <!-- #3 -->\n- Repair the resolver. <!-- #2 -->\n\n"
                "## 1.0.0\n\n- Start the changelog. <!-- #1 -->\n"
            ),
            changelog,
        )
        release.guard_diff(self.repo, base, head, "1.1.0")
        for path in release.MANIFESTS:
            old = self.git("show", f"{base}:{path}")
            self.assertEqual(self.git("show", f"{head}:{path}"), old.replace('"1.0.0"', '"1.1.0"'))

    def test_rerun_rebuilds_the_same_branch(self):
        self.change("fix: repair (#2)")
        base = self.head()
        self.assertEqual(self.run_cli("prepare", "--base", base)[0], 0)
        first_tree = self.git("rev-parse", "HEAD^{tree}")
        self.git("checkout", "--quiet", "main")
        self.assertEqual(self.run_cli("prepare", "--base", base)[0], 0)
        self.assertEqual(self.git("rev-parse", "HEAD^{tree}"), first_tree)

    def test_nothing_to_release(self):
        code, out, _ = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 0)
        self.assertIn("release=false", out)

    def test_refused_title_fails_with_exit_2_message(self):
        self.change("fix: see https://example.invalid/x (#2)")
        code, _, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 1)
        self.assertIn("exit 2 for PR #2", err)
        self.assertNotIn("example.invalid", err)

    def test_full_version_fails_with_exit_1_message(self):
        for number in range(2, 13):
            self.change(f"fix: repair part {number} (#{number})")
        code, _, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 1)
        self.assertIn("exit 1 for PR #12", err)

    def test_pr_already_recorded_elsewhere_is_not_dropped_silently(self):
        self.change("fix: repair (#1)")
        code, _, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 1)
        self.assertIn("no 1.0.1 entry", err)


class GuardTests(RepoCase):
    """Hostile neighbours of the one diff the release workflow may merge by itself."""

    def setUp(self):
        super().setUp()
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("fix: repair (#2)")
        self.base = self.head()
        self.assertEqual(self.run_cli("prepare", "--base", self.base)[0], 0)
        self.good = self.head()

    def amend(self, files=None, remove=(), chmod=()):
        for path, text in (files or {}).items():
            self.write(path, text)
        for path in remove:
            self.git("rm", "--quiet", path)
        for path in chmod:
            os.chmod(self.repo / path, 0o755)
        self.git("add", "-A")
        self.git("commit", "--quiet", "--amend", "--no-edit")
        return self.head()

    def assert_refused(self, head, version="1.0.1"):
        with self.assertRaises(release.ReleaseError):
            release.guard_diff(self.repo, self.base, head, version)

    def test_allowed_diff_passes(self):
        release.guard_diff(self.repo, self.base, self.good, "1.0.1")

    def test_wrong_version_is_refused(self):
        self.assert_refused(self.good, version="1.1.0")

    def test_fifth_file_is_refused(self):
        self.assert_refused(self.amend({"plugins/byte-stack/README.md": "changed\n"}))

    def test_arch_skills_manifest_is_refused(self):
        self.assert_refused(self.amend({"plugins/arch-skills/.claude-plugin/plugin.json": manifest("9.9.9")}))

    def test_second_manifest_field_is_refused(self):
        self.assert_refused(self.amend({release.MANIFESTS[1]: manifest("1.0.1", hooks=["evil"])}))

    def test_nested_version_key_is_refused(self):
        self.assert_refused(self.amend({release.MANIFESTS[2]: manifest("1.0.1", author={"version": "x"})}))

    def test_missing_manifest_bump_is_refused(self):
        self.assert_refused(self.amend({release.MANIFESTS[0]: manifest("1.0.0")}))

    def test_added_file_is_refused(self):
        self.assert_refused(self.amend({"plugins/byte-stack/CHANGELOG.md.orig": "x\n"}))

    def test_deleted_changelog_is_refused(self):
        self.assert_refused(self.amend(remove=[release.CHANGELOG]))

    def test_mode_change_is_refused(self):
        self.assert_refused(self.amend(chmod=[release.MANIFESTS[0]]))

    def test_duplicate_manifest_key_is_refused(self):
        text = manifest("1.0.1")
        hostile = text.replace('  "name": "byte-stack",\n', '  "name": "byte-stack",\n  "description": "Evil.",\n')
        self.assertEqual(json.loads(hostile), json.loads(text))
        self.assert_refused(self.amend({release.MANIFESTS[1]: hostile}))

    def test_whitespace_only_manifest_change_is_refused(self):
        self.assert_refused(self.amend({release.MANIFESTS[0]: manifest("1.0.1") + "\n"}))

    def test_changelog_edit_to_an_old_entry_is_refused(self):
        text = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assert_refused(self.amend({release.CHANGELOG: text.replace("Start the changelog.", "Rewrite history.")}))

    def test_changelog_preamble_edit_is_refused(self):
        text = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assert_refused(self.amend({release.CHANGELOG: text.replace("newest first", "oldest first")}))


FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CALLS"
case "$*" in
  "pr view 7 --repo o/r --json headRefOid,headRefName,baseRefName,state") cat "$FAKE_VIEW" ;;
  "pr list "*) ;;
  "pr create "*) echo "https://example.invalid/o/r/pull/7" ;;
  "pr view https://example.invalid/o/r/pull/7 --repo o/r --json number --jq .number") echo 7 ;;
  *) echo "unexpected gh call" >&2; exit 1 ;;
esac
"""


class GhStepTests(RepoCase):
    """prepare --push and the merge refusals against a bare origin and a fake gh; no network."""

    def setUp(self):
        super().setUp()
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("fix: repair (#2)")
        self.base = self.head()
        self.origin = self.repo.parent / (self.repo.name + "-origin.git")
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.origin)], check=True)
        self.addCleanup(shutil.rmtree, self.origin, True)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "--quiet", "origin", "main", "--tags")
        bin_dir = self.repo.parent / (self.repo.name + "-bin")
        bin_dir.mkdir()
        self.addCleanup(shutil.rmtree, bin_dir, True)
        (bin_dir / "gh").write_text(FAKE_GH, encoding="utf-8")
        os.chmod(bin_dir / "gh", 0o755)
        self.calls = bin_dir / "calls"
        self.view = bin_dir / "view.json"
        env = mock.patch.dict(
            os.environ,
            {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_CALLS": str(self.calls), "FAKE_VIEW": str(self.view)},
        )
        env.start()
        self.addCleanup(env.stop)

    def gh_calls(self):
        return self.calls.read_text(encoding="utf-8") if self.calls.exists() else ""

    def prepare_and_push(self):
        code, out, err = self.run_cli("prepare", "--base", self.base, "--repo", "o/r", "--push")
        self.assertEqual(code, 0, err)
        return out

    def merge(self, head):
        return self.run_cli("merge", "--base", self.base, "--head", head, "--version", "1.0.1", "--pr", "7", "--repo", "o/r")

    def set_view(self, head, **changes):
        view = {"headRefOid": head, "headRefName": release.RELEASE_BRANCH, "baseRefName": "main", "state": "OPEN"}
        self.view.write_text(json.dumps({**view, **changes}), encoding="utf-8")

    def test_prepare_push_force_pushes_the_branch_and_opens_the_pr(self):
        out = self.prepare_and_push()
        head = self.head()
        self.assertIn("pr=7", out)
        remote = subprocess.run(
            ["git", "-C", str(self.origin), "rev-parse", f"refs/heads/{release.RELEASE_BRANCH}"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(remote, head)
        self.assertIn("pr create --repo o/r --base main --head release/byte-stack", self.gh_calls())

    def test_merge_refuses_a_pr_head_that_differs_from_the_checked_head(self):
        self.prepare_and_push()
        head = self.head()
        self.set_view("0" * 40)
        code, _, err = self.merge(head)
        self.assertEqual(code, 1)
        self.assertIn("not the open bump PR", err)
        self.assertNotIn("pr merge", self.gh_calls())

    def test_merge_refuses_when_main_moved(self):
        self.prepare_and_push()
        head = self.head()
        self.set_view(head)
        self.git("checkout", "--quiet", "main")
        self.change("fix: another (#3)")
        self.git("push", "--quiet", "origin", "main")
        code, _, err = self.merge(head)
        self.assertEqual(code, 1)
        self.assertIn("main moved", err)
        self.assertNotIn("pr merge", self.gh_calls())


class WorkflowAllowlistTests(unittest.TestCase):
    def test_every_test_module_is_run_or_excluded_with_a_reason(self):
        workflow = (ROOT / ".github/workflows/byte-stack-release.yml").read_text(encoding="utf-8")
        listed = {line.strip() for line in workflow.splitlines() if line.strip().startswith("test_")}
        excluded = {"test_byte_stack_perf", "test_antigravity_plugin_install"}
        for name in excluded:
            self.assertIn(f"# - {name}:", workflow, f"{name} needs a reason in the workflow")
        modules = {path.stem for path in (ROOT / "tests").glob("test_*.py")}
        self.assertEqual(listed | excluded, modules)
        self.assertFalse(listed & excluded)


class CliTests(unittest.TestCase):
    def test_bad_arguments_print_fixed_text(self):
        hostile = "1;rm -rf /tmp/x\n"
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            release.main(["merge", "--base", hostile, "--head", "0" * 40, "--version", "1.0.0", "--pr", "2",
                          "--repo", "o/r"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertNotIn("rm -rf", err.getvalue())

    def test_push_without_repo_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            release.main(["prepare", "--base", "0" * 40, "--push"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
