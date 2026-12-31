"""Run from any directory with python3 tests/test_byte_stack_release.py.

Covers .github/scripts/byte_stack_release.py in temporary git repositories with no network and no gh: the bump
rules, the plugins/byte-stack/ path filter, the PR number rule, tag repair and bootstrap, the release branch the
prepare step builds, the changelog entry for a refused title, a failing updater, a non-UTF-8 path and more than ten
PRs, and the diff guard with hostile neighbours of the allowed diff.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks
from cargo_build import BUILD

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/byte_stack_release.py"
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
BUILD_UPDATER, release.BUILD_UPDATER = release.BUILD_UPDATER, BUILD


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
        self.write("README.md", "repo\n")
        self.v1 = self.commit("feat(byte-stack): start at 1.0.0 (#1)")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def add_origin(self):
        self.origin = self.repo.parent / (self.repo.name + "-origin.git")
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.origin)], check=True)
        self.addCleanup(shutil.rmtree, self.origin, True)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "--quiet", "origin", "main", "--tags")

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

    def test_indented_or_quoted_breaking_marker_is_not_a_breaking_line(self):
        body = "Intro.\n\n    BREAKING CHANGE: an indented example.\n\nMore prose after the example."
        self.assertEqual(release.bump_level("docs: explain breaking changes (#2)", body), "patch")
        body = "Intro.\n\n> BREAKING CHANGE: a quoted example.\n\nMore prose after the example."
        self.assertEqual(release.bump_level("docs: explain breaking changes (#2)", body), "patch")

    def test_breaking_marker_at_a_line_start_counts_wherever_it_is(self):
        # No footer parsing: a body that quotes the token at a line start releases a major version it did not
        # need. That error is accepted so that a real breaking footer is never missed.
        cases = [
            "The docs show how to mark a break:\nBREAKING CHANGE: describe it here.\nThat line is an example.",
            "Note: intro.\n\nThe docs show how to mark a break:\nBREAKING CHANGE: describe it here.\nMore prose.",
            "BREAKING CHANGE:\nthe value starts on the next line.",
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(release.bump_level("docs: explain breaking changes (#2)", body), "major")

    def test_breaking_footer_value_with_a_blank_line_counts(self):
        # A footer value runs to the next footer token or the end of the message, blank lines included.
        cases = [
            "Explain the change.\n\nBREAKING CHANGE: Option names have changed.\n\nUpdate consumers to the new names.",
            "BREAKING CHANGE: Option names have changed.\n\nUpdate consumers.\n\nRefs: #12",
            "Body.\n\nBREAKING CHANGE: the flags are gone:\n\n- --foo\n- --bar\n\nCo-authored-by: A <a@example.invalid>",
            "Body.\n\nBREAKING CHANGE: the flags are gone:\n\n* --foo\n* --bar\n\nCo-authored-by: A <a@example.invalid>",
            "Body.\n\nBREAKING CHANGE: the flags are gone.\n\n---------\n\nCo-authored-by: A <a@example.invalid>",
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(release.bump_level("fix(parser): repair option parsing (#2)", body), "major")

    def test_breaking_footer_of_an_inner_squash_item_counts(self):
        # A squashed commit that declared a break puts that break in the release.
        cases = [
            "* feat!: drop the flag\n\nBREAKING CHANGE: the flag is gone.\n\n* fix: repair",
            "* feat!: drop the flag\n\nBREAKING CHANGE: the flag is gone.\n\n* fix: repair\n\n"
            "---------\n\nCo-authored-by: A <a@example.invalid>",
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(release.bump_level("fix: repair (#2)", body), "major")

    def test_breaking_footer_among_other_trailers_counts(self):
        cases = [
            "Body.\n\nRefs: #12\nBREAKING CHANGE: the flag is gone.\nCo-Authored-By: A <a@example.invalid>",
            "Body.\n\nBREAKING CHANGE: the flag is gone.\n\nCo-authored-by: A <a@example.invalid>",
            "BREAKING-CHANGE: the flag is gone.\nwhich a second footer line explains.",
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(release.bump_level("fix: repair (#2)", body), "major")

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

    def test_breaking_footer_that_ends_in_an_asterisk_list_gives_major(self):
        # Only a body that opens with a `* ` item is a GitHub squash list, so this list is footer value text.
        body = "Explain the change.\n\nBREAKING CHANGE: Remove the legacy flags.\n\n* --old-name\n* --older-name"
        self.change("fix(parser): drop legacy flags (#2)", body=body)
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "2.0.0")

    def test_breaking_footer_after_an_opening_asterisk_list_gives_major(self):
        # A hand-written description can open with a `* ` list, like a GitHub squash body.
        body = (
            "* Removes an obsolete flag.\n\n"
            "BREAKING CHANGE: Stop accepting the legacy flags.\n\n"
            "* --old-name\n"
            "* --older-name"
        )
        self.change("fix(parser): remove legacy flags (#2)", body=body)
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "2.0.0")

    def test_github_default_squash_body_of_a_feat_gives_minor(self):
        body = (
            "* feat: add the expand command\n\n"
            "* fix: repair the resolver\n\n"
            "Explain the resolver fix.\n\n"
            "---------\n\n"
            "Co-authored-by: A <a@example.invalid>\n"
            "Co-authored-by: B <b@example.invalid>"
        )
        self.change("feat(byte-stack): add the expand command (#2)", body=body)
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "1.1.0")

    def test_github_default_squash_body_of_a_fix_gives_patch(self):
        # Inner commit types and an inner `!` do not count: only the squash subject and a breaking token do.
        body = (
            "* feat: add a helper\n\n"
            "* fix!: repair the resolver\n\n"
            "---------\n\n"
            "Co-authored-by: A <a@example.invalid>"
        )
        self.change("fix(byte-stack): repair the resolver (#2)", body=body)
        self.assertEqual(release.plan_release(self.repo, self.head())["next"], "1.0.1")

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

    def test_tag_on_a_later_commit_fails(self):
        self.git("tag", "-d", "byte-stack-v1.0.0")
        feature = self.change("feat: add (#2)")
        self.git("tag", "byte-stack-v1.0.0", feature)
        self.change("fix: repair (#3)")
        with self.assertRaises(release.ReleaseError) as ctx:
            release.plan_release(self.repo, self.head())
        self.assertIn("not the commit that set version 1.0.0", str(ctx.exception))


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

    def bump_commit(self, version, subject, prs, body="", files=None):
        """Commit the three manifests at version and a changelog entry with one bullet per PR number."""
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        cut = changelog.index("## ")
        bullets = "".join(f"- Change {number}. <!-- #{number} -->\n" for number in prs)
        entry = f"## {version}\n\n{bullets}\n" if prs else ""
        changes = {path: manifest(version) for path in release.MANIFESTS}
        changes[release.CHANGELOG] = changelog[:cut] + entry + changelog[cut:]
        changes.update(files or {})
        return self.commit(subject, changes, body)

    def assert_repair_refused(self, text):
        code, out, err = self.run_cli("tag-repair", "--head", self.head())
        self.assertEqual(code, 1, out)
        self.assertIn(text, err)
        self.assertNotIn("tagged=", out)
        self.assertEqual(self.git("tag", "--list", "byte-stack-v1.1.0"), "")
        return err

    def test_repairs_a_missing_tag_after_a_merged_bump(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        bump = self.bump_commit("1.1.0", "chore(release): byte-stack 1.1.0 (#3)", [2])
        self.assertEqual(release.tag_repair_target(self.repo, self.head()), ("1.1.0", bump))

    def test_repair_refuses_a_patch_bump_that_records_a_feature(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        self.bump_commit("1.0.1", "chore: hand bump (#3)", [2])
        self.assert_repair_refused("sets version 1.0.1, but the commits since tag byte-stack-v1.0.0 call for 1.1.0")
        self.assertEqual(self.git("tag", "--list", "byte-stack-v1.0.1"), "")

    def test_repair_refuses_a_bump_without_pending_plugin_changes(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.bump_commit("1.1.0", "chore: hand bump (#2)", [2])
        self.assert_repair_refused("sets version 1.1.0, but no commit since tag byte-stack-v1.0.0 changes plugins/byte-stack/")

    def test_repair_refuses_a_version_without_its_changelog_entry(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        bump = self.bump_commit("1.1.0", "chore: hand bump (#3)", [])
        err = self.assert_repair_refused("has no 1.1.0 entry at the top of plugins/byte-stack/CHANGELOG.md")
        self.assertIn(f"tag {bump} as byte-stack-v1.1.0 by hand", err)

    def test_repair_refuses_a_release_squash_the_diff_guard_refuses(self):
        # The post-merge guard refused this squash in an earlier run; a rerun must not tag it.
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        self.bump_commit("1.1.0", "chore(release): byte-stack 1.1.0 (#3)", [2], files={"README.md": "changed\n"})
        self.assert_repair_refused("the bump diff changes a file other than")

    def test_repair_refuses_a_hand_release_that_leaves_out_a_pending_pr(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("feat: add (#2)")
        self.change("fix: repair (#4)")
        bump = self.bump_commit("1.1.0", "chore: hand bump (#5)", [2])
        err = self.assert_repair_refused("does not record PR #4")
        self.assertIn(f"tag {bump} as byte-stack-v1.1.0 by hand", err)
        # Repair checks the commit that set the version, so a later changelog fix does not clear the refusal.
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.commit("docs: record PR 4 (#6)", {release.CHANGELOG: changelog.replace(
            "<!-- #2 -->\n", "<!-- #2 -->\n- Change 4. <!-- #4 -->\n", 1)})
        self.assert_repair_refused("does not record PR #4")
        # The remedy the message names: tag that commit by hand.
        self.git("tag", "byte-stack-v1.1.0", bump)
        code, out, err = self.run_cli("tag-repair", "--head", self.head())
        self.assertEqual((code, "tagged=false" in out), (0, True), err)

    def test_repairs_a_raced_squash_whose_late_commit_the_next_release_covers(self):
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("fix: repair (#2)")
        computed = self.head()
        self.change("feat: landed during the merge (#3)", path="plugins/byte-stack/feature.md")
        squash = self.bump_commit(
            "1.0.1", "chore(release): byte-stack 1.0.1 (#7)", [2], body=f"Release-Base: {computed}"
        )
        self.assertEqual(release.tag_repair_target(self.repo, self.head()), ("1.0.1", squash))

    def test_existing_tag_on_a_later_commit_is_refused(self):
        feature = self.change("feat: add (#2)")
        self.git("tag", "byte-stack-v1.0.0", feature)
        code, out, err = self.run_cli("tag-repair", "--head", self.head())
        self.assertEqual(code, 1)
        self.assertIn("tag byte-stack-v1.0.0 is not the commit that set version 1.0.0", err)
        self.assertNotIn("tagged=", out)

    def test_repair_then_prepare_releases_a_pending_feature_in_one_run(self):
        head = self.change("feat: add the next feature (#2)")
        code, out, _ = self.run_cli("tag-repair", "--head", head)
        self.assertEqual((code, "tagged=true" in out), (0, True))
        code, out, err = self.run_cli("prepare", "--base", head)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)

    def test_bootstrap_with_nothing_newer_releases_nothing(self):
        self.change("docs: root readme (#2)", path="README.md")
        head = self.head()
        self.assertEqual(self.run_cli("tag-repair", "--head", head)[0], 0)
        code, out, _ = self.run_cli("prepare", "--base", head)
        self.assertEqual(code, 0)
        self.assertIn("release=false", out)


class GitVariableTests(RepoCase):
    """Git sets GIT_DIR and others for its own hooks. They must not point a release at another repository (#217)."""

    def test_the_tag_goes_to_the_root_and_not_to_the_repository_of_the_variables(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        other, linked = Path(temp.name) / "other", Path(temp.name) / "linked"
        shutil.copytree(self.repo, other)  # it holds the same commit, so the command would succeed there too
        self.git("worktree", "add", "--quiet", "--detach", str(linked))
        redirects = git_env.redirects(other)
        for root in (self.repo, linked):
            for variables in ({"GIT_DIR": redirects["GIT_DIR"]}, redirects):
                with self.subTest(root=root.name, variables=list(variables)):
                    with mock.patch.dict(os.environ, variables), contextlib.redirect_stdout(io.StringIO()):
                        code = release.main(["--root", str(root), "tag-repair", "--head", self.v1])
                    in_other = subprocess.run(["git", "-C", str(other), "tag"], capture_output=True, text=True)
                    self.assertEqual((code, self.git("tag"), in_other.stdout), (0, "byte-stack-v1.0.0", ""))
                    self.git("tag", "-d", "byte-stack-v1.0.0")


class TagRepairPushTests(RepoCase):
    tag = "byte-stack-v1.0.0"

    def setUp(self):
        super().setUp()
        self.add_origin()

    def repair(self):
        return self.run_cli("tag-repair", "--head", self.head(), "--push")

    def origin_tag(self):
        return self.git("-C", str(self.origin), "for-each-ref", "--format=%(objectname)", f"refs/tags/{self.tag}")

    def test_retry_publishes_the_local_tag_after_a_rejected_push(self):
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        code, out, err = self.repair()
        self.assertEqual(code, 1, out)
        self.assertIn("git push failed", err)
        self.assertEqual(self.git("rev-parse", self.tag), self.v1)
        self.assertEqual(self.origin_tag(), "")

        hook.unlink()
        code, out, err = self.repair()
        self.assertEqual(code, 0, err)
        self.assertIn("tagged=false", out)
        self.assertEqual(self.origin_tag(), self.v1)

    def test_matching_annotated_tag_on_origin_stays_intact(self):
        self.git("tag", self.tag, self.v1)
        self.git("-C", str(self.origin), "tag", "-a", self.tag, "-m", "release", self.v1)
        remote = self.origin_tag()
        self.assertNotEqual(remote, self.v1)
        code, out, err = self.repair()
        self.assertEqual(code, 0, err)
        self.assertIn("tagged=false", out)
        self.assertIn("exists on origin", out)
        self.assertEqual(self.origin_tag(), remote)

    def test_conflicting_tag_on_origin_leaves_both_tags_intact(self):
        self.git("tag", self.tag, self.v1)
        later = self.change("fix: repair (#2)")
        self.git("push", "--quiet", "origin", f"{later}:refs/tags/{self.tag}")
        code, out, err = self.repair()
        self.assertEqual(code, 1, out)
        self.assertIn("different commit", err)
        self.assertNotIn("tagged=", out)
        self.assertEqual(self.git("rev-parse", self.tag), self.v1)
        self.assertEqual(self.origin_tag(), later)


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

    def test_title_the_changelog_refuses_gets_a_bullet_that_names_the_pr(self):
        # Valid Conventional Commit titles that are not one plain sentence with no links.
        self.change("feat(parser): handle aliases. Preserve case (#2)")
        base = self.change("fix: see https://example.invalid/x (#3)")
        code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)  # the bump still comes from the original feat subject
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assertIn(
            "## 1.1.0\n\n- See PR #3 for this change. <!-- #3 -->\n- See PR #2 for this change. <!-- #2 -->\n\n",
            changelog,
        )
        for text in (out, err, changelog):
            self.assertNotIn("aliases", text)
            self.assertNotIn("example.invalid", text)
        release.guard_diff(self.repo, base, self.head(), "1.1.0")

    def test_malformed_changelog_on_main_fails(self):
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.commit("docs: break the changelog (#2)", {release.CHANGELOG: changelog + "stray text\n"})
        code, _, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 1)
        self.assertIn("is not a valid changelog", err)

    def test_changelog_entry_above_the_next_version_fails(self):
        # A valid changelog whose newest entry is above the next version: a fixed bullet cannot repair that.
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        entry = "## 1.5.0\n\n- Jump ahead. <!-- #2 -->\n\n"
        later = changelog.replace("## 1.0.0", entry + "## 1.0.0")
        self.commit("docs: add a later entry (#2)", {release.CHANGELOG: later})
        code, _, err = self.run_cli("prepare", "--base", self.change("fix: repair (#3)"))
        self.assertEqual(code, 1)
        self.assertIn("the changelog's newest entry 1.5.0 is above version 1.0.1", err)

    def test_more_than_ten_prs_release_with_one_shared_bullet(self):
        for number in range(2, 12):
            self.change(f"fix: repair part {number} (#{number})")
        base = self.change("feat: add part 12 (#12)")
        old = (self.repo / release.CHANGELOG).read_bytes()
        code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)  # the feat in the shared bullet still counts
        new = (self.repo / release.CHANGELOG).read_bytes()
        sections = release.changelog_sections(new)
        self.assertEqual(sections[0]["version"], "1.1.0")
        self.assertEqual(len(sections[0]["bullets"]), 10)
        self.assertEqual(
            [bullet["line"] for bullet in sections[0]["bullets"][:2]], ["- Add part 12; repair part 11. <!-- #12 #11 -->", "- Repair part 10. <!-- #10 -->"]
        )
        self.assertTrue(all(release.records(sections, number) for number in range(2, 13)))
        self.assertTrue(new.endswith(old[old.index(b"## 1.0.0"):]))
        release.guard_diff(self.repo, base, self.head(), "1.1.0")

    def test_title_with_a_label_and_a_colon_releases(self):
        # title_to_sentence turns the subject into "Usage:.", which the updater would read as a second prefix.
        base = self.change("fix(cli): Usage: (#2)")
        code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.0.1", out)
        sections = release.changelog_sections((self.repo / release.CHANGELOG).read_bytes())
        self.assertEqual(sections[0]["version"], "1.0.1")
        self.assertTrue(release.records(sections[:1], 2))
        release.guard_diff(self.repo, base, self.head(), "1.0.1")

    def test_shared_bullet_that_forms_a_link_falls_back_and_every_pr_runs_the_updater(self):
        for number in range(2, 11):
            self.change(f"fix: repair part {number} (#{number})")
        self.change("fix(parser): recognize the closing token ](url) (#11)")
        base = self.change("feat(parser): parse an unmatched [ in a label (#12)")
        calls = []
        updater = release.updater()
        run = subprocess.run

        def track(cmd, *args, **kwargs):
            if cmd[0] == updater and cmd[1] != "parse":
                calls.append(cmd[1])
            return run(cmd, *args, **kwargs)

        with mock.patch.object(release.subprocess, "run", track):
            code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)
        self.assertEqual(calls, [str(number) for number in range(2, 13)])
        sections = release.changelog_sections((self.repo / release.CHANGELOG).read_bytes())
        self.assertEqual(len(sections[0]["bullets"]), 10)
        self.assertEqual(sections[0]["bullets"][0]["line"], "- See PRs #12, #11 for these changes. <!-- #12 #11 -->")
        self.assertTrue(all(release.records(sections[:1], number) for number in range(2, 13)))
        release.guard_diff(self.repo, base, self.head(), "1.1.0")

    def test_any_updater_failure_gives_a_bullet_that_names_the_pr(self):
        # Exit 2, exit 1, a crash, and exit 0 with no bullet all fall back. No title can stop a release.
        outcomes = iter([2, 1, 0, 3])
        updater = release.updater()
        run = subprocess.run

        def stub(cmd, *args, **kwargs):
            if cmd[0] == updater and cmd[1] != "parse":
                return subprocess.CompletedProcess(cmd, next(outcomes), "", "")
            return run(cmd, *args, **kwargs)

        for number in range(2, 6):
            base = self.change(f"fix: repair part {number} (#{number})")
        with mock.patch.object(release.subprocess, "run", stub):
            code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        expected = "".join(f"- See PR #{n} for this change. <!-- #{n} -->\n" for n in range(5, 1, -1))
        self.assertIn("## 1.0.1\n\n" + expected + "\n## 1.0.0", changelog)
        release.guard_diff(self.repo, base, self.head(), "1.0.1")

    def test_prepare_releases_a_pr_that_adds_a_latin_1_path(self):
        name = os.fsencode(self.repo / "plugins" / "byte-stack" / "legacy-") + b"\xe9.md"
        with open(name, "wb") as handle:
            handle.write(b"# Legacy notes\n")
        base = self.commit("feat: include the legacy notes (#2)")
        self.assertEqual(
            release.changed_plugin_files(self.repo, base), [os.fsdecode(b"plugins/byte-stack/legacy-\xe9.md")]
        )
        code, out, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assertIn("- Include the legacy notes. <!-- #2 -->", changelog)

    def test_pr_already_recorded_elsewhere_is_not_dropped_silently(self):
        self.change("fix: repair (#1)")
        code, _, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 1)
        self.assertIn("no 1.0.1 entry", err)

    def test_prepare_keeps_the_old_changelog_bytes(self):
        # Valid but not in the updater's rendered form: extra blank lines that a re-render would drop.
        old = (
            "# Changelog\n\nEach version lists user-visible changes to Byte Stack, newest first.\n\n\n"
            "## 1.0.0\n\n\n- Start the changelog. <!-- #1 -->\n\n"
        ).encode("utf-8")
        (self.repo / release.CHANGELOG).write_bytes(old)
        self.commit("docs: reformat the changelog (#2)")
        base = self.change("fix: repair (#3)")
        code, _, err = self.run_cli("prepare", "--base", base)
        self.assertEqual(code, 0, err)
        cut = old.index(b"## 1.0.0")
        entry = b"## 1.0.1\n\n- Repair. <!-- #3 -->\n- Reformat the changelog. <!-- #2 -->\n\n"
        expected = old[:cut] + entry + old[cut:]
        self.assertEqual((self.repo / release.CHANGELOG).read_bytes(), expected)
        release.guard_diff(self.repo, base, self.head(), "1.0.1")

    def test_prepare_releases_a_pr_that_changes_only_a_non_ascii_path(self):
        self.change("feat: add the café notes (#2)", path="plugins/byte-stack/café.md")
        self.assertEqual(release.changed_plugin_files(self.repo, self.head()), ["plugins/byte-stack/café.md"])
        code, out, err = self.run_cli("prepare", "--base", self.head())
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)
        changelog = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assertIn("- Add the café notes. <!-- #2 -->", changelog)

    def test_prepare_keeps_manifest_line_endings(self):
        crlf = {path: manifest("1.0.0").replace("\n", "\r\n") for path in release.MANIFESTS}
        for path, text in crlf.items():
            (self.repo / path).write_bytes(text.encode("utf-8"))
        self.commit("chore: use CRLF (#2)")
        base = self.change("fix: repair (#3)")
        self.assertEqual(self.run_cli("prepare", "--base", base)[0], 0)
        for path, text in crlf.items():
            self.assertEqual((self.repo / path).read_bytes(), text.replace('"1.0.0"', '"1.0.1"').encode("utf-8"))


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

    def test_changelog_formatting_change_in_an_old_entry_is_refused(self):
        text = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        for hostile in (text + "\n", text.replace("## 1.0.0\n", "## 1.0.0 \n"), text.replace("## 1.0.0\n\n", "## 1.0.0\n")):
            with self.subTest(hostile=hostile):
                self.assertNotEqual(hostile, text)
                self.assert_refused(self.amend({release.CHANGELOG: hostile}))

    def test_changelog_line_ending_change_is_refused(self):
        text = (self.repo / release.CHANGELOG).read_text(encoding="utf-8")
        self.assert_refused(self.amend({release.CHANGELOG: text.replace("\n", "\r\n")}))

    def test_manifest_line_ending_change_is_refused(self):
        self.assert_refused(self.amend({release.MANIFESTS[1]: manifest("1.0.1").replace("\n", "\r\n")}))


BOT_AUTHOR = {"is_bot": True, "login": "app/github-actions"}
PERSON = {"is_bot": False, "login": "someone"}


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


class FakeGitHub:
    """Stands in for release.gh: PRs live in memory, branches and squash merges in the bare origin.

    The JSON fields match what gh 2.46 prints for pr list and pr view, including a bot author as
    {"is_bot": true, "login": "app/github-actions"}.
    """

    def __init__(self, origin):
        self.origin = origin
        self.prs = {}
        self.calls = []
        self.before_merge = None
        self.next_number = 7

    def ogit(self, *args, check=True):
        return subprocess.run(
            ["git", "-C", str(self.origin), *args], check=check, capture_output=True, text=True
        ).stdout.strip()

    def add_pr(self, author=BOT_AUTHOR, cross=False, owner="o", name="r", head_oid=None):
        number, self.next_number = self.next_number, self.next_number + 1
        self.prs[number] = {
            "number": number, "headRefName": release.RELEASE_BRANCH, "baseRefName": "main", "state": "OPEN",
            "author": author, "isCrossRepository": cross, "headRepositoryOwner": {"login": owner},
            "headRepository": {"name": name}, "mergeCommit": None, "head_oid": head_oid,
        }
        return number

    def view(self, number, fields):
        pr = dict(self.prs[number])
        branch = self.ogit("rev-parse", "--verify", "--quiet", f"refs/heads/{pr['headRefName']}", check=False)
        pr["headRefOid"] = pr["head_oid"] or branch or "0" * 40
        return {field: pr[field] for field in fields.split(",")}

    def fail(self, args):
        raise release.ReleaseError(f"gh {args[0]} {args[1]} failed (exit 1)")

    def __call__(self, *args):
        self.calls.append(args)
        if option(args, "--repo") != "o/r":
            self.fail(args)
        command = args[:2]
        if command == ("pr", "list"):
            fields = option(args, "--json")
            if option(args, "--jq") or option(args, "--head") != release.RELEASE_BRANCH or not fields:
                self.fail(args)
            return json.dumps(
                [self.view(n, fields) for n, pr in self.prs.items() if pr["state"] == "OPEN"]
            )
        if command == ("pr", "create"):
            number = self.add_pr()
            return f"https://github.com/o/r/pull/{number}"
        if command == ("pr", "view"):
            target = args[2]
            number = int(target.rsplit("/", 1)[-1])
            if number not in self.prs or option(args, "--jq"):
                self.fail(args)
            return json.dumps(self.view(number, option(args, "--json")))
        if command == ("pr", "edit"):
            if int(args[2]) not in self.prs:
                self.fail(args)
            return ""
        if command == ("pr", "merge"):
            number = int(args[2])
            pr = self.prs.get(number)
            head = option(args, "--match-head-commit")
            if pr is None or pr["state"] != "OPEN" or "--squash" not in args or self.view(number, "headRefOid")["headRefOid"] != head:
                self.fail(args)
            if self.before_merge:
                self.before_merge()
            main = self.ogit("rev-parse", "refs/heads/main")
            tree = self.ogit("merge-tree", "--write-tree", main, head).splitlines()[0]
            message = option(args, "--subject") + "\n\n" + (option(args, "--body") or "")
            squash = self.ogit("commit-tree", tree, "-p", main, "-m", message)
            self.ogit("update-ref", "refs/heads/main", squash, main)
            pr["state"], pr["mergeCommit"] = "MERGED", {"oid": squash}
            return ""
        self.fail(args)

    def made(self, verb):
        return [call for call in self.calls if call[:2] == ("pr", verb)]


class BuildUpdaterTests(unittest.TestCase):
    def test_the_release_builds_the_updater_alone_and_without_test_code(self):
        self.assertEqual(BUILD_UPDATER[:3], ["cargo", "build", "--locked"])
        package = BUILD_UPDATER[BUILD_UPDATER.index("--package") + 1]
        self.assertIn('name = "byte-stack-changelog"', (ROOT / "crates" / package / "Cargo.toml").read_text(encoding="utf-8"))
        built = {"executable": "/x/byte-stack-changelog"}
        for code, messages, expected in ((0, [{}, built], built["executable"]), (0, [{}], None), (1, [built], None)):
            with self.subTest(code=code, messages=messages):
                script = load_script()
                done = subprocess.CompletedProcess([], code, "\n".join(map(json.dumps, messages)))
                with mock.patch.object(script.subprocess, "run", return_value=done) as run:
                    if expected:
                        self.assertEqual(script.updater(), expected)
                    else:
                        self.assertRaisesRegex(script.ReleaseError, "did not build", script.updater)
                self.assertEqual(run.call_args.args, (BUILD_UPDATER,))


class GhStepTests(RepoCase):
    """prepare --push and merge against a bare origin and a fake gh; no network."""

    def setUp(self):
        super().setUp()
        self.git("tag", "byte-stack-v1.0.0", self.v1)
        self.change("fix: repair (#2)")
        self.base = self.head()
        self.add_origin()
        self.github = FakeGitHub(self.origin)
        patcher = mock.patch.object(release, "gh", self.github)
        patcher.start()
        self.addCleanup(patcher.stop)

    def prepare(self, base=None):
        return self.run_cli("prepare", "--base", base or self.base, "--repo", "o/r", "--push")

    def prepare_and_push(self):
        code, out, err = self.prepare()
        self.assertEqual(code, 0, err)
        return out

    def merge(self, head, base=None, version="1.0.1", pr="7"):
        return self.run_cli(
            "merge", "--base", base or self.base, "--head", head, "--version", version, "--pr", pr, "--repo", "o/r"
        )

    def origin_rev(self, ref):
        return self.github.ogit("rev-parse", ref)

    def test_prepare_push_force_pushes_the_branch_and_opens_the_pr(self):
        out = self.prepare_and_push()
        head = self.head()
        self.assertIn("pr=7", out)
        self.assertEqual(self.origin_rev(f"refs/heads/{release.RELEASE_BRANCH}"), head)
        self.assertEqual(len(self.github.made("create")), 1)
        self.assertEqual(self.github.made("edit"), [])

    def test_prepare_updates_the_pr_the_workflow_opened(self):
        number = self.github.add_pr()
        out = self.prepare_and_push()
        self.assertIn(f"pr={number}", out)
        self.assertEqual([call[2] for call in self.github.made("edit")], [str(number)])
        self.assertEqual(self.github.made("create"), [])

    def test_prepare_ignores_a_fork_pr_with_the_same_branch_name(self):
        fork = self.github.add_pr(author=PERSON, cross=True, owner="mallory", head_oid="f" * 40)
        out = self.prepare_and_push()
        self.assertNotIn(f"pr={fork}", out)
        self.assertEqual(self.github.made("edit"), [])
        self.assertEqual(len(self.github.made("create")), 1)

    def test_prepare_refuses_a_same_repo_pr_a_person_opened(self):
        number = self.github.add_pr(author=PERSON)
        code, _, err = self.prepare()
        self.assertEqual(code, 1)
        self.assertIn(f"PR #{number}", err)
        self.assertEqual(self.github.made("edit"), [])
        self.assertEqual(self.github.made("create"), [])

    def test_merge_refuses_a_pr_a_person_opened(self):
        self.prepare_and_push()
        self.github.prs[7]["author"] = PERSON
        code, _, err = self.merge(self.head())
        self.assertEqual(code, 1)
        self.assertIn("not the open bump PR", err)
        self.assertEqual(self.github.made("merge"), [])

    def test_merge_refuses_a_pr_from_another_repository(self):
        self.prepare_and_push()
        self.github.prs[7].update(isCrossRepository=True, headRepositoryOwner={"login": "mallory"})
        code, _, err = self.merge(self.head())
        self.assertEqual(code, 1)
        self.assertIn("not the open bump PR", err)
        self.assertEqual(self.github.made("merge"), [])

    def test_merge_refuses_a_pr_head_that_differs_from_the_checked_head(self):
        self.prepare_and_push()
        self.github.prs[7]["head_oid"] = "0" * 40
        code, _, err = self.merge(self.head())
        self.assertEqual(code, 1)
        self.assertIn("not the open bump PR", err)
        self.assertEqual(self.github.made("merge"), [])

    def test_merge_refuses_when_main_moved(self):
        self.prepare_and_push()
        head = self.head()
        self.git("checkout", "--quiet", "main")
        self.change("fix: another (#3)")
        self.git("push", "--quiet", "origin", "main")
        code, _, err = self.merge(head)
        self.assertEqual(code, 1)
        self.assertIn("main moved", err)
        self.assertEqual(self.github.made("merge"), [])

    def test_merge_squashes_and_tags_the_squash_commit(self):
        self.prepare_and_push()
        code, out, err = self.merge(self.head())
        self.assertEqual(code, 0, err)
        squash = self.origin_rev("refs/heads/main")
        self.assertEqual(self.origin_rev("refs/tags/byte-stack-v1.0.1^{commit}"), squash)
        self.assertEqual(self.origin_rev(f"{squash}^"), self.base)
        self.git("fetch", "--quiet", "--tags", "origin", "main")
        self.assertEqual(release.shared_version(self.repo, squash), "1.0.1")
        self.assertIsNone(release.plan_release(self.repo, squash))
        self.assertIn(f"tagged {squash}", out)

    def test_change_outside_the_plugin_during_the_merge_owes_no_release(self):
        self.prepare_and_push()
        head = self.head()

        def land_a_docs_change():
            self.git("checkout", "--quiet", "main")
            self.change("docs: root readme (#3)", path="README.md")
            self.git("push", "--quiet", "origin", "main")

        self.github.before_merge = land_a_docs_change
        code, out, err = self.merge(head)
        self.assertEqual(code, 0, err)
        squash = self.origin_rev("refs/heads/main")
        self.assertNotEqual(self.origin_rev(f"{squash}^"), self.base)
        self.assertEqual(self.origin_rev("refs/tags/byte-stack-v1.0.1^{commit}"), squash)
        self.assertIn("main moved during the merge", out)
        self.git("fetch", "--quiet", "--tags", "origin", "main")
        self.assertIsNone(release.plan_release(self.repo, squash))

    def test_change_that_lands_during_the_merge_is_released_next(self):
        self.prepare_and_push()
        head = self.head()

        def land_a_feature():
            self.git("checkout", "--quiet", "main")
            self.change("feat: add the next feature (#3)", path="plugins/byte-stack/feature.md")
            self.git("push", "--quiet", "origin", "main")

        self.github.before_merge = land_a_feature
        code, _, err = self.merge(head)
        self.assertEqual(code, 0, err)
        squash = self.origin_rev("refs/heads/main")
        self.assertEqual(self.origin_rev("refs/tags/byte-stack-v1.0.1^{commit}"), squash)
        self.git("fetch", "--quiet", "--tags", "origin", "main")
        self.assertIsNone(release.tag_repair_target(self.repo, squash))
        plan = release.plan_release(self.repo, squash)
        self.assertEqual(([entry["pr"] for entry in plan["commits"]], plan["next"]), ([3], "1.1.0"))
        code, out, err = self.run_cli("prepare", "--base", squash)
        self.assertEqual(code, 0, err)
        self.assertIn("version=1.1.0", out)
        self.assertIn("<!-- #3 -->", (self.repo / release.CHANGELOG).read_text(encoding="utf-8"))


class WorkflowTests(unittest.TestCase):
    """Text checks on the workflow file: the runner's Python has no YAML parser."""

    def setUp(self):
        self.text = (ROOT / ".github/workflows/byte-stack-release.yml").read_text(encoding="utf-8")
        self.steps = self.text.split("\n      - ")[1:]

    def step_index(self, step_id):
        matches = [i for i, step in enumerate(self.steps) if re.search(rf"^\s+id: {step_id}$", step, re.MULTILINE)]
        self.assertEqual(len(matches), 1, step_id)
        return matches[0]

    def test_every_push_to_main_starts_a_run(self):
        self.assertIn("\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n", self.text)

    def test_the_run_releases_the_fetched_main_not_the_event_commit(self):
        self.assertNotIn("github.sha", self.text)
        fetch = self.step_index("main")
        self.assertLess(fetch, self.step_index("tag"))
        self.assertIn("refs/remotes/origin/main", self.steps[fetch])

    def test_prepare_runs_after_a_tag_repair(self):
        self.assertNotRegex(self.steps[self.step_index("prepare")], r"(?m)^\s+if:")

    def test_the_pinned_rust_is_installed_before_the_release_script_builds_with_it(self):
        # tag-repair and prepare build the changelog updater with cargo.
        installs = [i for i, step in enumerate(self.steps) if "rustup default" in step]
        self.assertEqual(len(installs), 1)
        first_use = min(i for i, step in enumerate(self.steps) if "byte_stack_release.py" in step)
        self.assertLess(installs[0], first_use)
        self.assertNotRegex(self.steps[installs[0]], r"(?m)^\s+if:")
        pin = re.search(r"(?m)^rust-version = \"([^\"]+)\"$", (ROOT / "Cargo.toml").read_text(encoding="utf-8")).group(1)
        self.assertRegex(self.steps[installs[0]], rf"(?m)^\s+rustup default {re.escape(pin)}$")

    def test_the_checks_come_from_the_verify_script_alone(self):
        # tests/test_verify_script.py checks that the script runs every test module.
        self.assertIn("run: bash scripts/verify.sh --ci\n", self.text)
        self.assertNotRegex(self.text, r"\btest_\w+")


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
