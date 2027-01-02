"""Run from any directory with python3 tests/test_byte_stack_assets.py."""
import concurrent.futures
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "plugins/byte-stack/skills"
LAUNCH = SKILLS / "bmode/bin/launch.sh"
INIT = ["/bin/sh", str(LAUNCH), "byte-stack", "init"]


def setUpModule():
    """Drop the Git variables, so that a suite started by a Git hook does not write to that repo."""
    clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    patcher = mock.patch.dict(os.environ, clean, clear=True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class AssetTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "target with spaces"
        self.run_command(["git", "init", "-q", self.repo], self.temp)
        self.nested = self.repo / "nested"
        self.nested.mkdir()
        self.local = self.repo / ".byte-stack"
        # A selective skill installation cannot reach other plugin files.
        self.bundle = self.temp / "skills/bmode"
        shutil.copytree(SKILLS / "bmode", self.bundle)
        self.resolver = self.bundle / "bin/launch.sh"

    def run_command(self, args, cwd, code=0, env=None):
        result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env={**os.environ, **(env or {})})
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout if code == 0 else result.stderr

    def assets(self, *args, cwd=None, code=0, env=None):
        return self.run_command(["/bin/sh", self.resolver, "byte-stack", "assets", *args], cwd or self.nested, code, env)

    def snapshot(self):
        return {p.relative_to(self.local): (p.stat().st_mode, p.stat().st_mtime_ns,
                                            p.read_bytes() if p.is_file() else None)
                for p in self.local.rglob("*")}

    def test_init_preserves_user_files_and_completes_partial_tree(self):
        owned = self.local / "scripts/check.sh"
        owned.parent.mkdir(parents=True)
        owned.write_text("#!/bin/sh\nexit 0\n")
        owned.chmod(0o751)
        before = self.snapshot()[owned.relative_to(self.local)]
        self.run_command(INIT, self.nested)
        self.assertEqual({p.name for p in self.local.iterdir()},
                         {"scripts", "playbooks", "references", "workflows"})
        after = self.snapshot()
        self.assertEqual(before, after[owned.relative_to(self.local)])
        self.assertIn("Already initialized", self.run_command(INIT, self.repo))
        self.assertEqual(after, self.snapshot())

    def test_init_conflict_and_concurrent_retry(self):
        self.local.mkdir()
        (self.local / "scripts").symlink_to(self.temp, target_is_directory=True)
        self.run_command(INIT, self.repo, 2)
        self.assertEqual([p.name for p in self.local.iterdir()], ["scripts"])
        (self.local / "scripts").unlink()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.run_command(INIT, self.repo), range(2)))
        self.assertEqual(len(list(self.local.glob("*/.gitkeep"))), 4)

    def test_local_bundle_custom_and_malformed(self):
        key = "investigation.md"
        self.assertIn("bundled\t", self.assets("resolve", "playbooks", key))
        self.assertFalse(self.local.exists())
        d = self.local / "playbooks"
        d.mkdir(parents=True)
        (d / key).write_text("Follow the local instructions.")
        (d / "custom.md").write_text("Use when: verify custom selection\n")
        self.assertEqual(self.assets("resolve", "playbooks", key).strip(), f"repo\t{d / key}")
        self.assertIn("custom.md\tverify custom selection", self.assets("list-playbooks"))
        self.assertIn("investigation.md\tAnswer a read-only", self.assets("list-playbooks"))
        self.assertIn("custom.md", self.assets("resolve", "playbooks", "missing.md", code=1))
        (d / key).write_text("")
        self.assertIn("empty asset", self.assets("resolve", "playbooks", key, code=2))

    def test_key_without_md_and_listed_source(self):
        bundled = self.assets("resolve", "playbooks", "investigation.md")
        self.assertEqual(self.assets("resolve", "playbooks", "investigation"), bundled)
        d = self.local / "playbooks"
        d.mkdir(parents=True)
        override = d / "investigation.md"
        override.write_text("Follow the local instructions.")
        (d / "custom.md").write_text("Use when: verify custom selection\n")
        self.assertEqual(self.assets("resolve", "playbooks", "investigation").strip(), f"repo\t{override}")
        self.assertIn(f"repo\t{d / 'custom.md'}", self.assets("resolve", "playbooks", "custom"))
        workflow = self.local / "workflows/checks/preflight.md"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("Run the checks.")
        self.assertEqual(self.assets("resolve", "workflows", "checks/preflight").strip(), f"repo\t{workflow}")
        # Hostile neighbours of a key without `.md` are still refused.
        for key in ["", "..", "../outside", "x/..", "x/", "/outside", "a\\b", "c:x"]:
            with self.subTest(key=key):
                self.assertIn("invalid asset key", self.assets("resolve", "playbooks", key, code=2))
        for key in ["bug-fix.txt", "bug-fix.", "notes.md.bak"]:
            with self.subTest(key=key):
                self.assertIn("expected a Markdown key", self.assets("resolve", "playbooks", key, code=2))
        owner = SKILLS / "how"
        self.assertEqual(self.assets("--owner", owner, "resolve", "references", "explorer-prompt"),
                         f"bundled\t{owner / 'references/explorer-prompt.md'}\n")
        # The listing ends each line with the file's source; an override without a trigger keeps the bundled one.
        listed = self.assets("list-playbooks").splitlines()
        self.assertIn("custom.md\tverify custom selection\trepo", listed)
        self.assertTrue(any(line.startswith("investigation.md\tAnswer a read-only") and line.endswith("\trepo")
                            for line in listed))
        self.assertTrue(any(line.startswith("bug-fix.md\t") and line.endswith("\tbundled") for line in listed))
        self.assertIn("checks/preflight.md\t\trepo", self.assets("list", "workflows").splitlines())

    def listing(self, *args):
        """Run a command that must exit 0 and return its (stdout lines, stderr lines)."""
        result = subprocess.run(["/bin/sh", self.resolver, "byte-stack", "assets", *args], cwd=self.nested, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines(), result.stderr.splitlines()

    def test_list_warns_about_broken_files_and_prints_the_rest(self):
        bundled, warnings = self.listing("list", "playbooks")
        self.assertEqual(warnings, [])
        d = self.local / "playbooks"
        (d / "sub").mkdir(parents=True)
        (d / "good one.md").write_text("Use when: a good one.\n")
        (d / "sub/also-good.md").write_text("Use when: another.\n")
        (d / "no-trigger.md").write_text("# Broken\n\nNo trigger.\n")
        (d / "empty.md").write_text("")
        (d / "open.md").write_text("---\nkind: playbooks\n")
        (d / "sub/two.md").write_text('---\nuse-when: "one"\n---\n\nUse when: two\n')
        (d / "latin.md").write_bytes(b"Use when: \xff\n")
        (d / "link.md").symlink_to(d / "good one.md")
        (d / "bad:name.md").write_text("Use when: a name that resolve refuses.\n")
        (d / "new\nline.md").write_text("Use when: a name on two lines.\n")
        os.mkfifo(d / "pipe.md")
        # Files that are no playbooks, and hidden ones, give no entry and no warning.
        (d / "notes.txt").write_text("")
        (d / ".draft.md").write_text("")
        want = sorted([*bundled, "good one.md\ta good one.\trepo", "sub/also-good.md\tanother.\trepo"])
        for command in (["list", "playbooks"], ["list-playbooks"]):
            with self.subTest(command=command):
                listed, warnings = self.listing(*command)
                self.assertEqual(sorted(listed), want)
                prefix = "warning: skipped .byte-stack/playbooks/"
                self.assertEqual(sorted(warnings), sorted([
                    f"{prefix}no-trigger.md: missing 'Use when: ' description",
                    f"{prefix}empty.md: empty asset",
                    f"{prefix}open.md: unterminated frontmatter",
                    f"{prefix}sub/two.md: conflicting trigger descriptions",
                    f"{prefix}latin.md: file is not valid UTF-8",
                    f"{prefix}link.md: symlink in asset path",
                    # A name that is not a valid key is not printed.
                    "warning: skipped a file: invalid asset key",
                    "warning: skipped a file: invalid asset key",
                    f"{prefix}pipe.md: expected regular file",
                ]))
        # resolve still works for a good key, and still refuses an unknown key with the broken file's error.
        self.assertEqual(self.assets("resolve", "playbooks", "good one"), f"repo\t{d / 'good one.md'}\n")
        for name in ("bad:name.md", "new\nline.md", "latin.md", "link.md", "open.md", "pipe.md", "empty.md", "sub/two.md"):
            (d / name).unlink()
        self.assertEqual(self.assets("resolve", "playbooks", "no-trigger"), f"repo\t{d / 'no-trigger.md'}\n")
        self.assertIn("missing 'Use when: ' description", self.assets("resolve", "playbooks", "missing", code=2))

    def test_resolve_names_an_unknown_key_beside_a_fault_of_a_name_or_a_folder(self):
        def closed_folder(path):
            path.mkdir()
            path.chmod(0)
            self.addCleanup(lambda: path.exists() and path.chmod(0o700))

        for kind, name, make in (
            ("playbooks", "bad:name.md", lambda path: path.write_text("Use when: a name that resolve refuses.\n")),
            ("playbooks", "investigation.md", Path.mkdir),
            ("references", "briefs", lambda path: path.write_text("")),
            ("playbooks", "closed", closed_folder),
        ):
            with self.subTest(name=name, kind=kind):
                if make is closed_folder and os.geteuid() == 0:
                    self.skipTest("root can read every folder")
                path = self.local / kind / name
                path.parent.mkdir(parents=True)
                make(path)
                self.assertEqual(len(self.listing("list", kind)[1]), 1)
                self.assertIn(f"unknown {kind} key. Available: ", self.assets("resolve", kind, "missing.md", code=1))
                if path.is_dir():
                    path.chmod(0o700)
                shutil.rmtree(self.local)

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root can read every folder")
    def test_resolve_names_an_unknown_key_beside_a_kind_folder_that_cannot_be_listed(self):
        for kind in ("playbooks", "references"):
            for mode in (0o300, 0o100):
                with self.subTest(kind=kind, mode=oct(mode)):
                    folder = self.local / kind
                    folder.mkdir(parents=True)
                    (folder / "mine.md").write_text("Use when: the folder is closed.\n")
                    folder.chmod(mode)
                    self.addCleanup(lambda folder=folder: folder.exists() and folder.chmod(0o700))
                    self.assertIn(f"unknown {kind} key. Available: ", self.assets("resolve", kind, "missing.md", code=1))
                    self.assertEqual(self.assets("resolve", kind, "mine.md"), f"repo\t{folder / 'mine.md'}\n")
                    self.assertEqual(self.listing("list", kind)[1], [f"warning: skipped .byte-stack/{kind}: Permission denied"])
                    folder.chmod(0o700)
                    shutil.rmtree(self.local)

    def test_resolve_reports_a_broken_file_before_the_fault_of_its_name(self):
        path = self.local / "references/bad:name.md"
        path.parent.mkdir(parents=True)
        path.write_text("")
        self.assertIn("empty asset", self.assets("resolve", "references", "missing.md", code=2))

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root can read every folder")
    def test_list_keeps_the_bundled_files_when_the_repo_folder_is_closed(self):
        for kind in ("playbooks", "references"):
            with self.subTest(kind=kind):
                bundled = self.listing("list", kind)[0]
                folder = self.local / kind
                folder.mkdir(parents=True)
                folder.chmod(0)
                self.addCleanup(lambda folder=folder: folder.exists() and folder.chmod(0o700))
                self.assertEqual(self.listing("list", kind), (bundled, [f"warning: skipped .byte-stack/{kind}: Permission denied"]))

    def test_list_hides_an_owners_files_below_a_repo_file_with_the_folder_name(self):
        owner = self.temp / "owner"
        (owner / "playbooks/sub").mkdir(parents=True)
        (owner / "playbooks/sub/deep.md").write_text("Use when: deep.\n")
        (owner / "SKILL.md").write_text("---\nname: owner\n---\n")
        path = self.local / "playbooks/owner/sub"
        path.parent.mkdir(parents=True)
        path.write_text("")
        self.assertEqual(self.listing("--owner", owner, "list", "playbooks"),
                         ([], ["warning: skipped .byte-stack/playbooks/owner/sub: expected directory"]))
        self.assertIn("expected directory", self.assets("--owner", owner, "resolve", "playbooks", "sub/deep.md", code=2))

    def test_list_never_shows_a_bundled_file_that_a_broken_repo_path_hides(self):
        def empty_file(path):
            path.write_text("")

        def file_link(path):
            path.symlink_to(self.bundle / "SKILL.md")

        def folder_link(path):
            path.symlink_to(self.bundle, target_is_directory=True)

        for kind, name, hide, hidden, error in (
            ("playbooks", "investigation.md", empty_file, "investigation.md", "empty asset"),
            ("playbooks", "investigation.md", file_link, "investigation.md", "symlink in asset path"),
            ("playbooks", "investigation.md", Path.mkdir, "investigation.md", "expected regular file"),
            ("references", "briefs", folder_link, "briefs/reviewer.md", "symlink in asset path"),
        ):
            with self.subTest(name=name, hide=hide.__name__):
                bundled = self.listing("list", kind)[0]
                self.assertTrue(any(line.startswith(f"{hidden}\t") for line in bundled))
                path = self.local / kind / name
                path.parent.mkdir(parents=True)
                hide(path)
                listed, warnings = self.listing("list", kind)
                self.assertEqual(warnings, [f"warning: skipped .byte-stack/{kind}/{name}: {error}"])
                self.assertEqual(listed, [line for line in bundled if not f"{line.split(chr(9))[0]}/".startswith(f"{name}/")])
                self.assertIn(error, self.assets("resolve", kind, hidden, code=2))
                shutil.rmtree(self.local)

    def test_list_keeps_a_repo_file_with_the_name_of_a_bundled_folder(self):
        bundled = self.listing("list", "references")[0]
        path = self.local / "references/briefs"
        path.parent.mkdir(parents=True)
        path.write_text("Our briefs.\n")
        listed, warnings = self.listing("list", "references")
        self.assertEqual(warnings, ["warning: skipped bundled references/briefs/: a repo file has this name"])
        self.assertEqual([line for line in listed if line.startswith("briefs")], ["briefs\t\trepo"])
        self.assertEqual([line for line in listed if not line.startswith("briefs")],
                         [line for line in bundled if not line.startswith("briefs/")])
        self.assertEqual(self.assets("resolve", "references", "briefs"), f"repo\t{path}\n")
        self.assertIn("expected directory", self.assets("resolve", "references", "briefs/reviewer.md", code=2))

    def test_list_names_a_broken_bundled_file_and_an_owned_repo_file(self):
        (self.bundle / "playbooks/investigation.md").write_text("")
        listed, warnings = self.listing("list-playbooks")
        self.assertEqual(warnings, ["warning: skipped bundled playbooks/investigation.md: empty asset"])
        self.assertTrue(any(line.startswith("bug-fix.md\t") for line in listed))
        # A good repo file still replaces the broken bundled one.
        override = self.local / "playbooks/investigation.md"
        override.parent.mkdir(parents=True)
        override.write_text("Use when: local.\n")
        listed, warnings = self.listing("list-playbooks")
        self.assertIn("investigation.md\tlocal.\trepo", listed)
        self.assertEqual(len(warnings), 1)

        owned = self.local / "references/how/explorer-prompt.md"
        owned.parent.mkdir(parents=True)
        owned.write_text("")
        listed, warnings = self.listing("--owner", SKILLS / "how", "list", "references")
        self.assertEqual(warnings, ["warning: skipped .byte-stack/references/how/explorer-prompt.md: empty asset"])
        self.assertFalse(any(line.startswith("explorer-prompt.md") for line in listed))

    def test_frontmatter_triggers_and_malformed_frontmatter(self):
        d = self.local / "playbooks"
        d.mkdir(parents=True)
        fm_path = d / "release-notes.md"
        fm_path.write_text(
            '---\nschema-version: 1\nuse-when: "Prepare release notes: tagged builds"\n---\n\n# Release notes\n\nCheck tags.\n',
            encoding="utf-8",
        )
        self.assertEqual(self.assets("resolve", "playbooks", "release-notes.md").strip(), f"repo\t{fm_path}")
        self.assertIn("release-notes.md\tPrepare release notes: tagged builds", self.assets("list-playbooks"))

        fm_path.write_text("---\nuse-when: Unterminated\n# Body\n", encoding="utf-8")
        self.assertIn("unterminated frontmatter", self.assets("resolve", "playbooks", "release-notes.md", code=2))

        fm_path.write_text("---\nuse-when: No body\n---\n   \n", encoding="utf-8")
        self.assertIn("empty asset", self.assets("resolve", "playbooks", "release-notes.md", code=2))

        fm_path.write_text("---\nuse-when: One\nuse-when: Two\n---\n\n# Title\n", encoding="utf-8")
        self.assertIn("duplicate frontmatter key", self.assets("resolve", "playbooks", "release-notes.md", code=2))

        fm_path.write_text(
            "---\nuse-when: Trigger from frontmatter\n---\n\nUse when: Trigger from body\n\n# Body\n",
            encoding="utf-8",
        )
        self.assertIn("conflicting trigger", self.assets("resolve", "playbooks", "release-notes.md", code=2))

    def test_reference_suffix_and_exact_precedence(self):
        refs = self.bundle / "references"
        self.assertEqual(self.assets("resolve", "references", "subagents"),
                         f"bundled\t{refs / 'subagents.md'}\n")
        local = self.local / "references/subagents.md"
        local.parent.mkdir(parents=True)
        local.write_text("Local reference")
        self.assertEqual(self.assets("resolve", "references", "subagents"), f"repo\t{local}\n")
        exact = refs / "subagents"
        exact.write_text("Exact reference")
        self.assertEqual(self.assets("resolve", "references", "subagents"), f"bundled\t{exact}\n")

    def test_reference_suffix_guards(self):
        for key in ("../subagents", "subagents/", ""):
            self.assertEqual(self.assets("resolve", "references", key, code=2), "assets resolve: invalid asset key\n")
        (self.bundle / "scripts").mkdir()
        (self.bundle / "scripts/other.md").write_text("Script")
        (self.bundle / "references/file.txt.md").write_text("Reference")
        for kind, key in (("references", "subagents.md.md"), ("references", "file.txt"),
                          ("references", "other"), ("scripts", "other")):
            self.assertTrue(self.assets("resolve", kind, key, code=1).startswith(
                f"unknown {kind} key. Available: "))
        link = self.bundle / "references/linked.md"
        link.symlink_to(self.temp / "outside")
        for key in ("linked.md", "linked"):
            self.assertEqual(self.assets("resolve", "references", key, code=2), "assets resolve: symlink in asset path\n")
        # A symlinked exact key is refused, not skipped in favour of its regular <key>.md.
        exact_link = self.bundle / "references/pair"
        (self.bundle / "references/pair.md").write_text("Reference")
        exact_link.symlink_to(self.temp / "outside")
        self.assertEqual(self.assets("resolve", "references", "pair", code=2), "assets resolve: symlink in asset path\n")

    def test_script_workflow_helper_and_unsafe_keys(self):
        self.run_command(INIT, self.nested)
        for kind, key in [("scripts", "check.py"), ("workflows", "release.md")]:
            path = self.local / kind / key
            path.write_text("raise RuntimeError('probe was executed')")
            self.assertIn(str(path), self.assets("resolve", kind, key))
        owner = SKILLS / "how"
        args = ["--owner", owner, "resolve", "references", "explorer-prompt.md"]
        self.assertIn("bundled\t", self.assets(*args))
        override = self.local / "references/how/explorer-prompt.md"
        override.parent.mkdir()
        override.write_text("Use this prompt.")
        self.assertIn(str(override), self.assets(*args))
        override.unlink()
        override.symlink_to(self.temp / "outside")
        self.assertIn("symlink", self.assets(*args, code=2))
        for key in ["../outside.md", "/outside.md", "x/../outside.md"]:
            self.assertIn("invalid asset key", self.assets("resolve", "references", key, code=2))

    def test_worktree_and_outside_git(self):
        self.run_command(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                          "commit", "-qm", "fixture", "--allow-empty"], self.repo)
        linked = self.temp / "linked"
        self.run_command(["git", "worktree", "add", "-q", "--detach", linked], self.repo)
        path = self.local / "playbooks/investigation.md"
        path.parent.mkdir(parents=True)
        path.write_text("Main checkout only.")
        self.assertIn("bundled\t", self.assets("resolve", "playbooks", path.name, cwd=linked))
        self.assertIn("bundled\t", self.assets("resolve", "playbooks", path.name, cwd=self.temp))
        self.assertIn("Git worktree", self.run_command(INIT, self.temp, 2))
        self.assertFalse((self.temp / ".byte-stack").exists())

    def test_inherited_git_variables_do_not_change_the_worktree(self):
        path = self.local / "playbooks/shipping.md"
        path.parent.mkdir(parents=True)
        path.write_text("# Shipping\n\nUse when: Main checkout.\n")
        self.run_command(["git", "add", "."], self.repo)
        self.run_command(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                          "commit", "-qm", "fixture"], self.repo)
        linked = self.temp / "linked"
        self.run_command(["git", "worktree", "add", "-q", "--detach", linked], self.repo)
        linked_path = linked / ".byte-stack/playbooks/shipping.md"
        (linked / "nested").mkdir()
        outside = self.temp / "outside"
        outside.mkdir()
        git_dir = str(self.repo / ".git")
        linked_git_dir = str(self.repo / ".git/worktrees/linked")
        missing = str(self.temp / "missing")
        repo_file, linked_file = f"repo\t{path.resolve()}\n", f"repo\t{linked_path.resolve()}\n"
        bundled = f"bundled\t{self.bundle.resolve() / 'playbooks/shipping.md'}\n"
        for name, cwd, env, expected in (
            ("no variables", self.nested, {}, repo_file),
            ("own GIT_DIR", self.nested, {"GIT_DIR": git_dir}, repo_file),
            ("empty GIT_DIR", self.nested, {"GIT_DIR": ""}, repo_file),
            ("GIT_WORK_TREE", self.nested, {"GIT_DIR": git_dir, "GIT_WORK_TREE": str(outside)}, repo_file),
            ("GIT_COMMON_DIR", self.nested, {"GIT_COMMON_DIR": missing}, repo_file),
            ("GIT_OBJECT_DIRECTORY", self.nested, {"GIT_OBJECT_DIRECTORY": missing}, repo_file),
            ("GIT_INDEX_FILE", self.nested, {"GIT_INDEX_FILE": missing}, repo_file),
            ("linked, no variables", linked / "nested", {}, linked_file),
            ("linked, hook's GIT_DIR", linked / "nested", {"GIT_DIR": linked_git_dir}, linked_file),
            ("linked, main GIT_DIR", linked / "nested", {"GIT_DIR": git_dir}, linked_file),
            ("outside, GIT_DIR", outside, {"GIT_DIR": git_dir}, bundled),
            ("outside, GIT_DIR and GIT_WORK_TREE", outside,
             {"GIT_DIR": git_dir, "GIT_WORK_TREE": str(self.repo)}, bundled),
        ):
            with self.subTest(name):
                self.assertEqual(self.assets("resolve", "playbooks", "shipping.md", cwd=cwd, env=env), expected)

    def test_delegated_brief_and_report_use_same_local_template(self):
        briefs = self.bundle / "references/briefs"
        local = self.local / "references/briefs"
        local.mkdir(parents=True)
        (local / "reviewer.md").write_text(
            "# Review {{TASK_ID}}\n{{SHARED_RULES}}\n"
            "````markdown\n**Verdict:** PASS | REVISE\n## Local evidence\n\n````\n")
        data = self.temp / "values.json"
        data.write_text(json.dumps({"TASK_ID": "fixture", "RUN_DIR": str(self.temp)}))
        output = self.run_command(["/bin/sh", self.resolver, "byte-stack", "fill-brief", "reviewer",
                                   "--values", data], self.nested)
        self.assertIn("# Review fixture", output)
        self.assertIn("## Local evidence", output)
        report = self.temp / "report.md"
        report.write_text("**Verdict:** PASS\n## Local evidence\nReviewed the local override at `a.py:1`.")
        self.assertIn("PASS", self.run_command(
            ["/bin/sh", self.resolver, "byte-stack", "check-report", "reviewer", report], self.nested))

    def test_bundled_reviewer_brief_applies_the_repo_coding_standards(self):
        brief = (SKILLS / "bmode/references/briefs/reviewer.md").read_text(encoding="utf-8")
        rules = brief.split("## Reviewer rules", 1)[1].split("\n## ", 1)[0]
        numbers = [int(line.split(".", 1)[0]) for line in rules.splitlines() if line[:1].isdigit()]
        self.assertEqual(numbers, list(range(1, 8)))
        standards = ("CODING_STANDARDS.md", "AGENTS.md", "docs/standards.md")
        self.assertEqual([rules.index(name) for name in standards], sorted(rules.index(name) for name in standards))
        self.assertNotIn("file.ts", brief)
        self.assertNotIn("```ts", brief)
        data = self.temp / "values.json"
        data.write_text(json.dumps({"TASK_ID": "fixture", "RUN_DIR": str(self.temp), "REPO_ROOT": str(self.repo), "BASE": "base",
                                     "HEAD": "head", "GOAL": "goal", "ISSUE": "none", "EXTRA_CONSTRAINTS": "none"}))
        output = self.run_command(["/bin/sh", self.resolver, "byte-stack", "fill-brief", "reviewer",
                                   "--values", data], self.nested)
        for name in standards:
            self.assertIn(name, output)
        self.assertNotIn("{{", output.split("## Report", 1)[0])

    def test_bundled_implementor_brief_checks_the_reviewers_unhappy_paths(self):
        reviewer = (SKILLS / "bmode/references/briefs/reviewer.md").read_text(encoding="utf-8")
        reviewer_rules = reviewer.split("## Reviewer rules", 1)[1].split("\n## ", 1)[0]
        match = re.search(r";\s*([^;]+?\bpaths);", reviewer_rules)
        self.assertIsNotNone(match, "reviewer brief lost its unhappy-paths list")
        paths_phrase = match.group(1)
        words = [w for w in re.split(r"(?:,\s*|\s+)and\s+|,\s*", paths_phrase.removesuffix(" paths")) if w]
        self.assertEqual(words, ["error", "empty", "retry", "concurrent"])

        run_dir = self.temp / "impl-run"
        run_dir.mkdir()
        data = self.temp / "implementor.json"
        data.write_text(json.dumps({
            "TASK_ID": "fixture",
            "RUN_DIR": str(run_dir),
            "BRANCH": "feature/fixture",
            "BASE_SHA": "0123456789abcdef",
            "EXPECTED_HEAD": "0123456789abcdef",
            "PLAYBOOK": "feature.md",
            "ISSUE_NUMBER": "1",
            "DOOR": "two-way door",
            "PLAN_PATH": "none: the spec below is the plan",
            "SPEC": "fixture",
            "OWNED_FILES": "tests",
            "EXTRA_CONSTRAINTS": "none",
        }))
        output = self.run_command(["/bin/sh", self.resolver, "byte-stack", "fill-brief", "implementor",
                                   "--values", data], self.nested)
        self.assertNotIn("{{", output)

        body, report = output.split("\n## Report\n", 1)
        rules = body.split("## Implementor rules", 1)[1].split("\n## ", 1)[0]
        rule_lines = [line for line in rules.splitlines() if line[:1].isdigit()]
        self.assertEqual([int(line.split(".", 1)[0]) for line in rule_lines], list(range(1, len(rule_lines) + 1)))
        unhappy = next((line for line in rule_lines if "**Try the unhappy paths.**" in line), "")
        # Whole phrases, because single words such as `DONE` survive an edit that reverses the rule.
        for phrase in (
            f"Before you report `DONE`, run the {paths_phrase} of each behavior you changed.",
            "Fix a failure that your change caused or the spec covers, and list any other under Blockers and risks.",
            "For each behavior, record every one of the four in the Checks table",
            "the case and its result, why that path can't happen, or why you couldn't run it here",
            "When the design rules a state out, leave the code alone.",
            "If no behavior changed, say so in one line.",
        ):
            self.assertIn(phrase, unhappy)

        checks = report.split("## 5. Checks", 1)[1].split("\n## ", 1)[0]
        rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
                for line in checks.splitlines() if line.startswith("|")]
        matching = [row for row in rows if row and row[0].lower() == paths_phrase.lower()]
        self.assertEqual(len(matching), 1, f"expected one Checks row for {paths_phrase!r}, got {rows}")
        self.assertEqual(len(matching[0]), 4)
        self.assertEqual(matching[0][-1], "each case and its result, why it can't happen, or why you couldn't run it here")

        # The rule sends other failures to this section, so a `DONE` report needs a place for them.
        blockers = report.split("## 7. Blockers and risks", 1)[1].split("\n## ", 1)[0]
        self.assertIn("<for DONE: each failure you left alone, the command that shows it, and why your change didn't cause it>",
                      blockers)

    def test_bundled_briefs_use_language_neutral_examples(self):
        briefs = sorted((SKILLS / "bmode/references/briefs").rglob("*.md"))
        self.assertTrue(briefs)
        for path in briefs:
            with self.subTest(brief=path.name):
                brief = path.read_text(encoding="utf-8")
                self.assertNotRegex(brief, r"path/to/file\.\w+")
                # Plain fences, plus markdown, json and diff, are the only fence tags a brief may use.
                self.assertNotRegex(brief, r"(?m)^`{3,}[ \t]*(?!(?:markdown|json|diff)[ \t]*$)[^`\s]")

    def test_delegation_reference_stops_a_replaced_delegate_before_reusing_its_worktree(self):
        text = (SKILLS / "bmode/references/subagents.md").read_text(encoding="utf-8")
        self.assertIn("cancel", text)
        self.assertIn("reuse its worktree", text)
        self.assertIn("new checkout", text)

    def test_explain_the_number_card_covers_text_search_counts(self):
        text = (SKILLS / "bmode/references/principles/principle-explain-the-number.md").read_text(encoding="utf-8")
        _, frontmatter, body = text.split("---\n", 2)
        # Whole phrases, because single words such as "count" survive an edit that reverses the rule.
        self.assertIn("Apply before you measure, and before you trust, report, or act on a number you measured: "
                      "a speedup, a regression, a throughput, "
                      "a latency, or an eval result. Also apply before you report a count from a text search.", frontmatter)
        for phrase in (
            "Every rule is for a number you measured. For a count from a text search, skip the first two.",
            "Name the result that would change a decision, and the noise floor. "
            "Stop when the run-to-run spread is larger than the effect.",
            "Name the resource or code path that bounds the result, such as a core, a lock, the disk, the network, or the "
            "load generator itself. Get it from a profile or from system counters taken during a run, then map it to source. "
            "A guess from reading the code is not a limiter. "
            "If you cannot say why the number is not twice as good, you do not know what you measured.",
            "The usual suspects are errors, skipped or cached work, code that never ran, an untuned side (one left on default "
            "settings), noise, and a piece too small to matter end to end. For a count from a text search, the suspects are "
            "matches that aren't what you count, such as a comment or a second mention in the same file, and files that the "
            "search skips.",
            "Put the run count, the spread, and the limiter in the notes or a linked artifact. "
            "For a count from a text search, give both patterns and the scope searched instead.",
            "For a performance number, run the before and the after with the same command, data, machine, and runtime version, "
            "alternate them, and repeat until you know the run-to-run spread. For an eval result, ask the same of the trials: "
            "did every run do the task, does the gap hold across trials and models, and does the scenario matter. "
            "For a count from a text search, widen the pattern once and read what it newly matches before you report it. "
            "Add the new matches that are real to the count and leave out the rest.",
            "You skipped this when a run started without the result that would change a decision, "
            "when the evidence behind a number has no run count, no spread, or no named limiter, "
            "or when the time saved is larger than the time the changed piece took. "
            "For a count from a text search, you skipped this only when you didn't rule out its suspects, didn't widen the "
            "pattern once and read the new matches, or left either pattern or the scope searched out of the evidence.",
        ):
            self.assertIn(phrase, body)
        # "Skip the first two" points at places in the list, so the rules keep their order.
        rules = re.findall(r"^- \*\*(.+?)\*\*", body, re.M)
        self.assertEqual(rules, [
            "Write the decision before you run.",
            'Ask "why not double?"',
            "List what else the number could be measuring, and rule out each one with evidence.",
            "Keep the evidence with the number.",
        ])
        investigation = (SKILLS / "bmode/playbooks/investigation.md").read_text(encoding="utf-8").split("---\n", 2)[2]
        self.assertIn("Before you report a number that you measured, or a count from a text search, apply `principle-explain-the-number`.", investigation)

    def filled_delegate_briefs(self):
        common = {"TASK_ID": "fixture", "RUN_DIR": str(self.temp), "EXTRA_CONSTRAINTS": "none"}
        roles = (
            ("implementor", {"BRANCH": "fix/fixture", "BASE_SHA": "base", "PLAYBOOK": "bug-fix.md",
                             "ISSUE_NUMBER": "1", "DOOR": "two-way door", "PLAN_PATH": "none",
                             "SPEC": "fixture", "OWNED_FILES": "tests"}),
            ("reviewer", {"REPO_ROOT": str(self.repo), "BASE": "base", "HEAD": "head", "GOAL": "goal", "ISSUE": "none"}),
            ("scout", {"REPO_ROOT": str(self.repo), "QUESTIONS": "1. one", "CONSUMER": "reviewer", "START_AREAS": "unknown"}),
        )
        for role, values in roles:
            data = self.temp / f"{role}.json"
            data.write_text(json.dumps({**common, **values}))
            output = self.run_command(["/bin/sh", self.resolver, "byte-stack", "fill-brief", role,
                                       "--values", data], self.nested)
            yield role, output

    def test_every_brief_tells_delegates_to_write_rerunnable_probes(self):
        rule = "takes the checkout path as its first argument"
        for role, output in self.filled_delegate_briefs():
            with self.subTest(role=role):
                self.assertIn(rule, output)
                self.assertIn(str(self.temp), output.split(rule, 1)[1].split("\n", 1)[0])
                self.assertIn("exact command that reruns it", output)

    def test_every_brief_places_test_server_rule_before_write_rules(self):
        for role, output in self.filled_delegate_briefs():
            with self.subTest(role=role):
                self.assertEqual(output.count("**Test servers.**"), 1)
                # A role that changes no file may skip every rule after this line, so the server rule comes before it.
                rule = output.split("**Test servers.**", 1)[1].split("The rest of these rules cover files you write.")
                self.assertEqual(len(rule), 2)
                # Whole lines, because single words such as "never" survive an edit that reverses the rule.
                self.assertEqual([line for line in rule[0].strip().splitlines() if line], [
                    "If you need a test server, use the one that this brief names, or start your own. Never use any other: "
                    "it may belong to another agent. For your own server:",
                    "1. Start it on a free port, not the project's default. Record the PID or container ID that the start "
                    "itself gives you, never one that you looked up by port or name.",
                    "2. Every page load and API call to this machine that your test sets off must reach your own servers "
                    "or one that this brief names, also a call that a page, a proxy or your server makes. Change each "
                    "local address that points at any other server, such as one on the project's default port. Before the "
                    "first request, confirm that every listener on each port that those calls use is a process you "
                    "recorded, a descendant of one, or a container you recorded. Only a server that this brief names "
                    "needs no such check. A matching working directory isn't proof, because another agent may work in the "
                    "same checkout.",
                    "3. If the port is taken or a listener isn't yours, stop the server you just started and start it again "
                    "on another free port. If you can't confirm that every listener is yours, or the project can't run on "
                    "another port, send no request and report the gap.",
                    "4. When you finish, stop every server you started, with its child processes, and no other. Then confirm "
                    "that none of them still listens.",
                ])

    def test_report_summary_block_is_required_capped_and_printed(self):
        check = ["/bin/sh", self.resolver, "byte-stack", "check-report"]
        for role in ("reviewer", "scout", "implementor", "gen-issue-decider"):
            with self.subTest(role=role):
                text = (self.bundle / f"references/briefs/{role}.md").read_text(encoding="utf-8")
                self.assertIn("\n## Summary\n", text.split("````markdown", 1)[1])
        head = "# Review report: fixture\n\n**Verdict:** PASS\n\nReady, see `a.py:1`.\n\n"
        rest = "".join(f"## {h}\n\nNo findings.\n\n" for h in ("1. Fit with the repo", "2. Findings, most urgent first", "3. Checks run", "4. Hand-offs", "5. Gaps"))
        report = self.temp / "report.md"

        def check_report(*args, summary_lines=None, code=0):
            if summary_lines is not None or not args or args[0] != "--summary":
                block = "## Summary\n\n" + "".join(f"- line {n}\n" for n in range(summary_lines)) + "\n" if summary_lines else ""
                report.write_text(head + block + rest)
            result = subprocess.run([*check, *args, report], cwd=self.nested, capture_output=True, text=True)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return result.stdout

        self.assertIn("PASS", check_report("reviewer", summary_lines=12))
        self.assertIn("missing heading: ## Summary", check_report("reviewer", summary_lines=0, code=1))
        self.assertIn("## Summary has 13 lines; the cap is 12", check_report("reviewer", summary_lines=13, code=1))
        check_report("reviewer", summary_lines=4)
        self.assertEqual(check_report("--summary").splitlines(), ["## Summary", "", "- line 0", "- line 1", "- line 2", "- line 3"])
        self.assertIn("no ## Summary block", check_report("--summary", summary_lines=0, code=1))
        # Reports with no valid block fail validation and --summary alike.
        for label, block, problem in (
                ("near heading", "## Summary of findings\n\n- line\n\n", "missing heading: ## Summary"),
                ("fenced example", "````markdown\n## Summary\n\n- line\n````\n\n", "missing heading: ## Summary"),
                ("13 lines with blanks", "## Summary\n" + "- bullet\n\n" * 6 + "- last\n\n", "## Summary has 13 lines; the cap is 12"),
                ("13 bullets", "## Summary\n" + "- bullet\n" * 13 + "\n", "## Summary has 13 lines; the cap is 12")):
            with self.subTest(label=label):
                report.write_text(head + block + rest)
                reason = "no ## Summary block" if problem.startswith("missing") else problem
                for args, says in ((["reviewer"], problem), (["--summary"], reason)):
                    result = subprocess.run([*check, *args, report], cwd=self.nested, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(says, result.stdout)

    def test_summary_block_finds_the_block_or_says_why_not(self):
        report = self.temp / "report.md"
        tail = "\n## 1. Fit\n\nNo findings.\n"
        fixtures = {
            "exact": ("# R\n\n## Summary\n\n- a\n- b\n" + tail, (3, 6)),
            "12 lines with blanks": ("## Summary\n\n" + "- a\n\n" * 5 + "- b\n- c\n" + tail, (1, 14)),
            "near heading": ("## Summary of findings\n\n- a\n" + tail, "no ## Summary block"),
            "fenced example": ("````markdown\n## Summary\n\n- a\n````\n" + tail, "no ## Summary block"),
            "fenced example, then the block": ("```\n## Summary\n```\n\n## Summary\n- a\n" + tail, (5, 6)),
            "13 lines with blanks": ("## Summary\n" + "- bullet\n\n" * 6 + "- last\n" + tail, "## Summary has 13 lines; the cap is 12"),
            "13 bullets": ("## Summary\n" + "- bullet\n" * 13 + tail, "## Summary has 13 lines; the cap is 12"),
            "empty": ("## Summary\n\n" + tail, "## Summary is empty"),
        }
        for label, (text, expected) in fixtures.items():
            with self.subTest(label=label):
                lines = text.splitlines()
                report.write_text(text, encoding="utf-8")
                result = subprocess.run(["/bin/sh", self.resolver, "byte-stack", "check-report", "--summary", report],
                                        cwd=self.nested, capture_output=True, text=True)
                if isinstance(expected, str):
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(expected, result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.splitlines(), lines[expected[0] - 1:expected[1]])

    def test_resolve_and_override_untrusted_content_reference(self):
        out = self.assets("resolve", "references", "untrusted-content.md").strip()
        source, resolved_str = out.split("\t", 1)
        resolved = Path(resolved_str)
        self.assertEqual(source, "bundled")
        self.assertEqual(resolved, self.bundle / "references/untrusted-content.md")
        text = resolved.read_text(encoding="utf-8")
        self.assertLess(len(text.splitlines()), 60)
        self.assertIn("untrusted-content.md\t\tbundled", self.assets("list", "references").splitlines())

        override = self.local / "references/untrusted-content.md"
        override.parent.mkdir(parents=True)
        override.write_text("# Local untrusted content policy\n\nFollow repo rules.\n", encoding="utf-8")
        self.assertEqual(
            self.assets("resolve", "references", "untrusted-content.md").strip(),
            f"repo\t{override}",
        )

    def test_resolve_plugin_evals_reference(self):
        source, resolved = self.assets("resolve", "references", "plugin-evals.md").strip().split("\t", 1)
        self.assertEqual(source, "bundled")
        self.assertEqual(Path(resolved), self.bundle / "references/plugin-evals.md")
        self.assertIn("plugin-evals.md\t\tbundled", self.assets("list", "references").splitlines())


class DriftAndPinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.claude_dir = self.temp / "claude"
        self.codex_dir = self.temp / "codex"
        self.claude_dir.mkdir()
        self.codex_dir.mkdir()
        self.run_dir = self.temp / "run"
        self.run_dir.mkdir()
        self.base_env = {
            **{k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"},
            "HOME": str(self.temp / "home"),
            "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "CODEX_HOME": str(self.codex_dir),
            "GEMINI_HOME": str(self.temp / "gemini"),
        }
        (self.temp / "home").mkdir()

    def make_plugin_root(self, parent, version, *, shipping_text="Old shipping.\n", include_pr_check=False, orphaned=False):
        plugin_root = parent / version
        skill_root = plugin_root / "skills" / "bmode"
        shutil.copytree(SKILLS / "bmode", skill_root)
        (plugin_root / ".claude-plugin").mkdir(parents=True)
        (plugin_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "byte-stack"}), encoding="utf-8")
        (plugin_root / ".codex-plugin").mkdir(parents=True)
        (plugin_root / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"name": "byte-stack", "version": version}), encoding="utf-8"
        )
        (skill_root / "playbooks" / "shipping.md").write_text(
            f"# Shipping\n\nUse when: Land an approved change.\n\n{shipping_text}", encoding="utf-8"
        )
        pr_script = skill_root / "scripts" / "pr_check.sh"
        if not include_pr_check and pr_script.exists():
            pr_script.unlink()
        elif include_pr_check and not pr_script.exists():
            pr_script.parent.mkdir(exist_ok=True)
            pr_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        if orphaned:
            (plugin_root / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
        return plugin_root, skill_root

    def write_claude_registry(self, install_path, version, commit_sha):
        plugins_dir = self.claude_dir / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)
        reg = {
            "version": 2,
            "plugins": {
                "byte-stack@josh-skills": [
                    {
                        "scope": "user",
                        "installPath": str(install_path),
                        "version": version,
                        "gitCommitSha": commit_sha,
                    }
                ]
            },
        }
        (plugins_dir / "installed_plugins.json").write_text(json.dumps(reg), encoding="utf-8")

    def run_assets(self, resolver, *args, cwd=None, code=0, env=None):
        result = subprocess.run(
            ["/bin/sh", str(resolver), "byte-stack", "assets", *args],
            cwd=cwd or self.run_dir,
            env=env or self.base_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout, result.stderr

    def fill_implementor_brief(self, skill, checkout, run_dir):
        values = self.temp / f"{run_dir.name}.json"
        values.write_text(json.dumps({
            "TASK_ID": "fixture",
            "RUN_DIR": str(run_dir),
            "BRANCH": "fix/fixture",
            "PLAYBOOK": "bug-fix.md",
            "ISSUE_NUMBER": "1",
            "DOOR": "two-way door",
            "PLAN_PATH": "none: the spec below is the plan",
            "SPEC": "fixture",
            "OWNED_FILES": "tests",
            "EXTRA_CONSTRAINTS": "none",
        }), encoding="utf-8")
        result = subprocess.run(["/bin/sh", str(skill / "bin/launch.sh"), "byte-stack", "fill-brief", "implementor", "--values", str(values)],
                                cwd=checkout, env=self.base_env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return run_dir / "brief.md"

    def test_root_matches_loaded_install(self):
        plugin, skill = self.make_plugin_root(self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack", "1.0.0")
        self.write_claude_registry(plugin, "1.0.0", "abc123")
        resolver = skill / "bin/launch.sh"
        args = ("--cwd", self.temp)
        report, _ = self.run_assets(resolver, *args, "check", "--project", self.run_dir, "--json")
        root = json.loads(report)["loaded"]["root"]
        self.assertEqual(self.run_assets(resolver, *args, "root", "--project", self.run_dir), (root + "\n", ""))

    def test_root_default_owner_and_refusals(self):
        resolver = SKILLS / "bmode/bin/launch.sh"
        self.assertEqual(self.run_assets(resolver, "root"), (str((SKILLS / "bmode").resolve()) + "\n", ""))
        # A symlinked SKILL.md is not an installed skill, as in check.
        linked = self.temp / "linked-skill"
        linked.mkdir()
        (linked / "SKILL.md").symlink_to(SKILLS / "bmode/SKILL.md")
        self.assertEqual(self.run_assets(resolver, "--owner", linked, "root", code=2),
                         ("", "assets root: missing installed skill for --owner\n"))
        # Other commands still accept that owner, as before root existed.
        self.assertEqual(self.run_assets(resolver, "--owner", linked, "list-playbooks"), ("", ""))
        # A root that cannot be printed on one line is refused with fixed text.
        odd = self.temp / "odd\nskill"
        odd.mkdir()
        (odd / "SKILL.md").write_text("---\nname: odd\n---\n")
        self.assertEqual(self.run_assets(resolver, "--owner", odd, "root", code=2),
                         ("", "assets root: cannot print skill directory on one line\n"))

    def test_root_missing_owner(self):
        self.assertEqual(self.run_assets(SKILLS / "bmode/bin/launch.sh", "--owner", self.temp / "private",
                                         "root", code=2), ("", "assets root: missing installed skill for --owner\n"))

    def test_incident_replay_detects_drift_added_script_and_pinned_helpers(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        old_plugin, old_skill = self.make_plugin_root(
            cache_base, "ba7edf0e1622", shipping_text="Merge when checks pass.\n", include_pr_check=False, orphaned=True
        )
        new_plugin, new_skill = self.make_plugin_root(
            cache_base, "171f80800625", shipping_text="Run scripts/pr_check.sh before merge.\n", include_pr_check=True
        )
        self.write_claude_registry(new_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")

        # Three pinned helpers matching the 2026-12-04 incident layout.
        (self.run_dir / "prep.sh").write_text(f"#!/bin/sh\nLAUNCH='{old_skill}/bin/launch.sh'\n", encoding="utf-8")
        (self.run_dir / "rev.sh").write_text(f"#!/bin/sh\n# review\nsh '{old_skill}/bin/launch.sh' byte-stack assets list-playbooks\n", encoding="utf-8")
        (self.run_dir / "fix.sh").write_text(f"#!/bin/sh\nset -e\n# fix\nROOT={old_plugin}\n", encoding="utf-8")

        out, _ = self.run_assets(old_skill / "bin/launch.sh", "check", code=1)
        self.assertIn("changed: playbooks/shipping.md", out)
        self.assertIn("added: scripts/pr_check.sh", out)
        self.assertIn("orphaned:", out)

        raw_json, _ = self.run_assets(
            old_skill / "bin/launch.sh", "check", "--scan", str(self.run_dir), "--json", code=1
        )
        data = json.loads(raw_json)
        self.assertEqual(data["status"], "drift")
        self.assertTrue(data["loaded"]["orphaned"])
        self.assertEqual(data["loaded"]["version"], "ba7edf0e1622")
        self.assertEqual(len(data["drifts"]), 1)
        self.assertIn("playbooks/shipping.md", data["drifts"][0]["changed"])
        self.assertIn("scripts/pr_check.sh", data["drifts"][0]["added"])
        self.assertEqual(data["drifts"][0]["version"], "171f80800625")

        pinned_by_name = {(Path(hit["path"]).name, hit["line"]) for hit in data["pinned_paths"]}
        self.assertEqual(pinned_by_name, {("prep.sh", 2), ("rev.sh", 3), ("fix.sh", 4)})

        # Unchanged fixture (loaded == installed == new root, no pinned scripts) exits 0.
        clean_dir = self.temp / "clean-run"
        clean_dir.mkdir()
        (clean_dir / "notes.md").write_text("Use byte-stack assets, not plugins/cache/<marketplace>/<plugin>/<version>/.\n", encoding="utf-8")
        ok_out, _ = self.run_assets(new_skill / "bin/launch.sh", "check", "--scan", str(clean_dir), code=0)
        self.assertIn("ok:", ok_out)
        ok_json, _ = self.run_assets(new_skill / "bin/launch.sh", "check", "--scan", str(clean_dir), "--json", code=0)
        self.assertEqual(json.loads(ok_json)["status"], "ok")

    def test_record_watches_external_rules_and_survives_old_root_cleanup(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        old_plugin, old_skill = self.make_plugin_root(
            cache_base, "ba7edf0e1622", shipping_text="Old rule.\n", include_pr_check=False
        )
        self.write_claude_registry(old_plugin, "ba7edf0e1622", "ba7edf0e16220000000000000000000000000000")

        agents_md = self.temp / "AGENTS.md"
        standards_md = self.temp / "standards.md"
        agents_md.write_text("Rule v1\n", encoding="utf-8")
        standards_md.write_text("Standards v1\n", encoding="utf-8")
        manifest = self.run_dir / "manifest.json"

        self.run_assets(
            old_skill / "bin/launch.sh",
            "record",
            "--out",
            str(manifest),
            "--watch",
            str(agents_md),
            str(standards_md),
            code=0,
        )
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(recorded["host"], "claude")
        self.assertEqual(recorded["plugin_version"], "ba7edf0e1622")
        self.assertIn("SKILL.md", recorded["files"])
        self.assertIn("playbooks/shipping.md", recorded["files"])
        self.assertIn("references/claims.md", recorded["files"])

        # Manifest lives in run_dir and holds loaded_root, yet check skips its own manifest and exits 0.
        self.run_assets(old_skill / "bin/launch.sh", "check", "--manifest", str(manifest), code=0)

        # Modifying a watched rule file triggers exit 1 and names that file.
        agents_md.write_text("Rule v2\n", encoding="utf-8")
        raw, _ = self.run_assets(old_skill / "bin/launch.sh", "check", "--manifest", str(manifest), "--json", code=1)
        data = json.loads(raw)
        self.assertEqual(data["watched"], [{"path": str(agents_md), "status": "changed"}])

        # Removing a watched rule file reports it as removed.
        standards_md.unlink()
        raw, _ = self.run_assets(old_skill / "bin/launch.sh", "check", "--manifest", str(manifest), "--json", code=1)
        data = json.loads(raw)
        self.assertEqual(
            data["watched"],
            [
                {"path": str(agents_md), "status": "changed"},
                {"path": str(standards_md), "status": "removed"},
            ],
        )

        # Even after the old root is cleaned up, manifest hashes still give the file-level delta against a new install.
        new_plugin, new_skill = self.make_plugin_root(
            cache_base, "171f80800625", shipping_text="New rule.\n", include_pr_check=True
        )
        self.write_claude_registry(new_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")
        shutil.rmtree(old_plugin)
        raw, _ = self.run_assets(new_skill / "bin/launch.sh", "check", "--manifest", str(manifest), "--json", code=1)
        data = json.loads(raw)
        self.assertTrue(data["loaded"]["missing"])
        self.assertIn("playbooks/shipping.md", data["drifts"][0]["changed"])
        self.assertIn("scripts/pr_check.sh", data["drifts"][0]["added"])

    def test_identical_different_install_path_is_clean_unless_orphaned_and_codex_drift_detected(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        codex_cache = self.codex_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        c_plugin, c_skill = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="Same.\n", include_pr_check=True)
        self.write_claude_registry(c_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")
        x_plugin, x_skill = self.make_plugin_root(codex_cache, "2.3.0", shipping_text="Same.\n", include_pr_check=True)

        # Identical bmode files across Claude and Codex with no orphan marker -> clean (exit 0).
        self.run_assets(c_skill / "bin/launch.sh", "check", code=0)

        # Adding .orphaned_at to loaded root -> drift (exit 1) even when bmode files match.
        (c_plugin / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
        raw, _ = self.run_assets(c_skill / "bin/launch.sh", "check", "--json", code=1)
        self.assertTrue(json.loads(raw)["loaded"]["orphaned"])
        (c_plugin / ".orphaned_at").unlink()

        # Changing Codex's copy triggers drift from Codex discovery.
        (x_skill / "playbooks" / "shipping.md").write_text("# Shipping\n\nUse when: Land.\n\nUpdated in Codex.\n", encoding="utf-8")
        raw, _ = self.run_assets(c_skill / "bin/launch.sh", "check", "--json", code=1)
        data = json.loads(raw)
        self.assertEqual(data["drifts"][0]["source"], "codex")
        self.assertEqual(data["drifts"][0]["version"], "2.3.0")
        self.assertIn("playbooks/shipping.md", data["drifts"][0]["changed"])

    def test_source_checkout_skips_registry_and_uses_hashes_only(self):
        # Install a different version in Claude registry to prove source checkouts skip registry comparison.
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        inst_plugin, _ = self.make_plugin_root(cache_base, "171f80800625", shipping_text="Installed.\n", include_pr_check=True)
        self.write_claude_registry(inst_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")

        src_repo = self.temp / "src-repo"
        subprocess.run(["git", "init", "-q", str(src_repo)], check=True)
        src_skill = src_repo / "plugins" / "byte-stack" / "skills" / "bmode"
        shutil.copytree(SKILLS / "bmode", src_skill)
        (src_skill / "playbooks" / "shipping.md").write_text("# Shipping\n\nUse when: Land.\n\nLocal edit.\n", encoding="utf-8")

        raw, _ = self.run_assets(src_skill / "bin/launch.sh", "check", "--json", code=0)
        self.assertTrue(json.loads(raw)["loaded"]["source_checkout"])

        manifest = self.run_dir / "source-manifest.json"
        self.run_assets(src_skill / "bin/launch.sh", "record", "--out", str(manifest), code=0)
        self.run_assets(src_skill / "bin/launch.sh", "check", "--manifest", str(manifest), code=0)
        (src_skill / "playbooks" / "shipping.md").write_text("# Shipping\n\nUse when: Land.\n\nEdited again.\n", encoding="utf-8")
        raw, _ = self.run_assets(src_skill / "bin/launch.sh", "check", "--manifest", str(manifest), "--json", code=1)
        self.assertIn("playbooks/shipping.md", json.loads(raw)["drifts"][0]["changed"])

    def test_source_checkout_commit_ignores_inherited_git_dir(self):
        heads = {}
        for name in ("source", "other"):
            repo = self.temp / name
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", name, "--allow-empty"], check=True)
            heads[name] = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                         check=True, capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(heads["source"], heads["other"])
        skill = self.temp / "source/plugins/byte-stack/skills/bmode"
        shutil.copytree(SKILLS / "bmode", skill)
        raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--json",
                                 env={**self.base_env, "GIT_DIR": str(self.temp / "other/.git")})
        loaded = json.loads(raw)["loaded"]
        self.assertTrue(loaded["source_checkout"])
        self.assertEqual(loaded["git_commit"], heads["source"])

    def test_registry_errors_and_cli_fallback(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        old_plugin, old_skill = self.make_plugin_root(cache_base, "ba7edf0e1622", shipping_text="Old.\n", include_pr_check=False)
        new_plugin, _ = self.make_plugin_root(cache_base, "171f80800625", shipping_text="New.\n", include_pr_check=True)
        reg_path = self.claude_dir / "plugins" / "installed_plugins.json"
        reg_path.parent.mkdir(parents=True, exist_ok=True)

        # Corrupt JSON exits 2.
        reg_path.write_text("{corrupt", encoding="utf-8")
        self.run_assets(old_skill / "bin/launch.sh", "check", code=2)

        # Unreadable file falls back to `claude plugin list --json`.
        reg_path.write_text("{}", encoding="utf-8")
        reg_path.chmod(0)
        self.addCleanup(lambda: reg_path.chmod(0o600) if reg_path.exists() else None)

        fake_bin = self.temp / "fake-bin"
        fake_bin.mkdir()
        fake_claude = fake_bin / "claude"
        payload = json.dumps([
            {
                "id": "byte-stack@josh-skills",
                "version": "171f80800625",
                "scope": "user",
                "installPath": str(new_plugin),
            }
        ])
        fake_claude.write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
        fake_claude.chmod(0o755)

        if os.geteuid() != 0:
            env_with_fake = {**self.base_env, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}
            raw, _ = self.run_assets(old_skill / "bin/launch.sh", "check", "--json", code=1, env=env_with_fake)
            self.assertEqual(json.loads(raw)["drifts"][0]["version"], "171f80800625")

            env_no_claude = {**self.base_env, "PATH": str(self.temp / "empty-bin")}
            (self.temp / "empty-bin").mkdir(exist_ok=True)
            (self.temp / "empty-bin/uname").symlink_to(shutil.which("uname"))  # launch.sh needs it
            self.run_assets(old_skill / "bin/launch.sh", "check", code=2, env=env_no_claude)

        # Missing manifest / missing scan path exits 2.
        reg_path.chmod(0o600)
        reg_path.unlink()
        self.run_assets(old_skill / "bin/launch.sh", "check", "--manifest", str(self.temp / "missing.json"), code=2)
        self.run_assets(old_skill / "bin/launch.sh", "check", "--scan", str(self.temp / "missing-dir"), code=2)

    def test_filled_implementor_brief_passes_scan_without_pinned_path(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        plugin, skill = self.make_plugin_root(cache_base, "171f80800625", include_pr_check=True)
        self.write_claude_registry(plugin, "171f80800625", "171f808006254814a8a77f69aa0a065afb9bb9")
        checkout = self.temp / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "fixture", "--allow-empty"], cwd=checkout, check=True)
        run_dir = self.temp / "implementor-run"
        brief = self.fill_implementor_brief(skill, checkout, run_dir)
        brief_text = brief.read_text(encoding="utf-8")
        self.assertNotIn("plugins/cache/", brief_text)
        self.assertNotIn("{{", brief_text)
        playbook = (skill / "playbooks" / "bug-fix.md").read_text(encoding="utf-8")
        self.assertIn(playbook.split("---", 2)[2].strip(), brief_text)
        self.assertIn("Skills: `how`, `blast-radius`\n", brief_text)
        self.assertIn("Principles: `principle-fix-root-causes`", brief_text)
        raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(run_dir), "--json")
        self.assertEqual(json.loads(raw)["pinned_paths"], [])

    def test_filled_implementor_brief_uses_repo_local_playbook_override(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        plugin, skill = self.make_plugin_root(cache_base, "171f80800625", include_pr_check=True)
        self.write_claude_registry(plugin, "171f80800625", "171f808006254814a8a77f69aa0a065afb9bb9")
        checkout = self.temp / "override-checkout"
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "fixture", "--allow-empty"], cwd=checkout, check=True)
        local = checkout / ".byte-stack" / "playbooks"
        local.mkdir(parents=True)
        (local / "bug-fix.md").write_text(
            "---\nskills: how\nprinciples: principle-fix-root-causes\n---\n\n"
            "# Local bug fix\n\nUse when: Reproduce a local defect.\n\nLOCAL_OVERRIDE_BODY\n",
            encoding="utf-8",
        )
        run_dir = self.temp / "override-run"
        brief = self.fill_implementor_brief(skill, checkout, run_dir)
        brief_text = brief.read_text(encoding="utf-8")
        self.assertIn("LOCAL_OVERRIDE_BODY", brief_text)
        self.assertNotIn("Reproduce the observed failure", brief_text)
        self.assertIn("Skills: `how`", brief_text)
        self.assertIn("Principles: `principle-fix-root-causes`", brief_text)

    def test_a_saved_check_log_in_the_run_folder_is_reported(self):
        cache = self.codex_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        _, skill = self.make_plugin_root(cache, "2.4.0")
        resolver = skill / "bin/launch.sh"
        self.run_assets(resolver, "record", "--out", "manifest.json")
        check = (resolver, "check", "--manifest", "manifest.json")
        output, _ = self.run_assets(*check)
        log = self.run_dir / "check.log"
        log.write_text(output, encoding="utf-8")
        for scan in ((), ("--scan", "."), ("--scan", "check.log")):
            with self.subTest(scan=scan):
                raw, _ = self.run_assets(*check, *scan, "--json", code=1)
                self.assertEqual([Path(hit["path"]).name for hit in json.loads(raw)["pinned_paths"]], ["check.log"])

    def test_scan_skips_symlinks_and_rejects_hostile_neighbours_of_any_type_and_size(self):
        cache_base = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        plugin, skill = self.make_plugin_root(cache_base, "171f80800625", shipping_text="Same.\n", include_pr_check=True)
        self.write_claude_registry(plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")

        scan_dir = self.temp / "scan-clean"
        scan_dir.mkdir()
        # Allowed placeholder and variable forms must pass cleanly.
        (scan_dir / "placeholders.md").write_text(
            "\n".join([
                "plugins/cache/<marketplace>/<plugin>/<version>/skills/bmode",
                "plugins/cache/*/byte-stack/*/skills/bmode",
                "plugins/cache/josh-skills/byte-stack/$VERSION/skills/bmode",
                "plugins/cache/josh-skills/byte-stack/${VERSION}/skills/bmode",
                "myplugins/cache/josh-skills/byte-stack/ba7edf0e1622/skills/bmode",
            ]) + "\n",
            encoding="utf-8",
        )
        # A symlink is skipped.
        outside = self.temp / "outside.sh"
        outside.write_text("X=plugins/cache/josh-skills/byte-stack/ba7edf0e1622/skills/bmode\n", encoding="utf-8")
        (scan_dir / "link.sh").symlink_to(outside)
        (scan_dir / "bin").mkdir()
        (scan_dir / "bin" / "link.log").symlink_to(outside)

        self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(scan_dir), code=0)

        # A binary file and a file over 1 MiB are read to the end.
        for name, data in (("blob.bin", b"\x00plugins/cache/josh-skills/byte-stack/ba7edf0e1622/skills/bmode\n"),
                           ("huge.txt", b"a" * (1024 * 1024 + 10) + b"\n" + outside.read_bytes())):
            with self.subTest(name=name):
                (scan_dir / name).write_bytes(data)
                raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(scan_dir), "--json", code=1)
                self.assertEqual([hit["path"] for hit in json.loads(raw)["pinned_paths"]], [str(scan_dir / name)])
                (scan_dir / name).unlink()

        (scan_dir / "sub" / "bin").mkdir(parents=True)
        for name in ("brief.md", "brief.md.claims", "brief.md.log", "bin/helper.log", "sub/bin/helper.log", "executable.log",
                     "group-exec.log", "x.log.sh", ".log", "..log", "upper.LOG"):
            with self.subTest(name=name):
                path = scan_dir / name
                path.write_bytes(outside.read_bytes())
                if name == "executable.log":
                    path.chmod(0o755)
                if name == "group-exec.log":
                    path.chmod(0o610)
                raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(scan_dir), "--json", code=1)
                self.assertEqual([hit["path"] for hit in json.loads(raw)["pinned_paths"]], [str(path)])
                path.unlink()

        # Hostile neighbours of allowed forms must all be rejected (per CODING_STANDARDS.md).
        hostile_cases = [
            "plugins/cache/josh-skills/byte-stack/ba7edf0e1622/<file>",
            "plugins/cache//josh-skills/byte-stack/ba7edf0e1622/skills/bmode",
            "plugins/cache/./josh-skills/byte-stack/ba7edf0e1622/skills/bmode",
            "plugins\\/cache\\/josh-skills\\/byte-stack\\/ba7edf0e1622\\/skills",
            "plugins\\cache\\josh-skills\\byte-stack\\2.3.0\\skills",
            "plugins%2Fcache%2Fjosh-skills%2Fbyte-stack%2Fba7edf0e1622%2Fskills",
            "plugins/cache/josh-skills/byte-stack/ba7edf0e1622;echo hi",
            "plugins/cache/josh-skills/byte-stack/ba7edf0e1622|cat",
            "plugins/cache/josh-skills/byte-stack/ba7edf0e1622&&true",
            'ROOT="~/.claude/plugins/cache/josh-skills/byte-stack/171f80800625"',
            "~/.codex/plugins/cache/josh-skills/byte-stack/2.3.0/skills/bmode",
            "~/.codex/plugins/cache/josh-skills/byte-stack/v2.4.0-rc.1/skills/bmode",
        ]
        for idx, sample in enumerate(hostile_cases):
            with self.subTest(sample=sample):
                case_file = self.temp / f"hostile-{idx}.sh"
                case_file.write_text(f"echo {sample}\n", encoding="utf-8")
                raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(case_file), "--json", code=1)
                data = json.loads(raw)
                self.assertEqual(len(data["pinned_paths"]), 1, sample)
                self.assertEqual(data["pinned_paths"][0]["line"], 1)


    def test_recorded_cross_host_difference_passes_until_a_new_update(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        codex_cache = self.codex_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        c_old, _ = self.make_plugin_root(claude_cache, "ba7edf0e1622", shipping_text="Old.\n")
        self.write_claude_registry(c_old, "ba7edf0e1622", "ba7edf0e16220000000000000000000000000000")
        _, x_skill = self.make_plugin_root(codex_cache, "2.4.0", shipping_text="New.\n", include_pr_check=True)
        resolver = x_skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"

        # Unrecorded, the older Claude copy is drift; once recorded at run start it is reported but not new.
        self.run_assets(resolver, "check", code=1)
        self.run_assets(resolver, "record", "--out", str(manifest))
        raw, _ = self.run_assets(resolver, "check", "--manifest", str(manifest), "--json", code=0)
        data = json.loads(raw)
        self.assertEqual(data["drifts"], [])
        self.assertEqual([(k["source"], k["version"]) for k in data["known"]], [("claude", "ba7edf0e1622")])
        self.assertIn("playbooks/shipping.md", data["known"][0]["changed"])

        check = (resolver, "check", "--manifest", str(manifest))
        clean, _ = self.run_assets(*check)
        self.assertTrue(clean.startswith("ok:"))
        self.assertEqual(len(clean.splitlines()), 1)
        verbose, _ = self.run_assets(*check, "--verbose")
        self.assertIn("recorded (not new): claude", verbose)
        self.assertIn("changed: playbooks/shipping.md", verbose)
        brief = self.run_dir / "brief.md"
        brief.write_text(str(x_skill), encoding="utf-8")
        drift, _ = self.run_assets(*check, code=1)
        self.assertIn("recorded (not new): claude", drift)
        brief.unlink()

        # A Claude update during the run is new drift, even though an older difference was recorded.
        c_new, c_new_skill = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="Newer.\n", include_pr_check=True)
        self.write_claude_registry(c_new, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")
        raw, _ = self.run_assets(resolver, "check", "--manifest", str(manifest), "--json", code=1)
        self.assertEqual(json.loads(raw)["drifts"][0]["version"], "171f80800625")

        # Recovery as documented. The old Claude session cannot re-record: the current install replaced
        # its root, so record exits 1; after re-reading the files, the new root's program records it.
        (c_old / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
        old_resolver = c_old / "skills" / "bmode" / "bin/launch.sh"
        self.run_assets(old_resolver, "record", "--out", str(manifest), code=1)
        self.run_assets(c_new_skill / "bin/launch.sh", "record", "--out", str(manifest))
        self.run_assets(resolver, "check", "--manifest", str(manifest), code=0)

    def test_record_refuses_a_root_the_current_install_already_replaced(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        _, old_skill = self.make_plugin_root(claude_cache, "ba7edf0e1622", shipping_text="Old.\n", include_pr_check=True)
        new_plugin, new_skill = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="New.\n",
                                                      include_pr_check=True)
        # The update changes the merge gate: the new review check blocks where the old one passed.
        (old_skill / "scripts/pr_check.sh").write_text("exit 0\n", encoding="utf-8")
        (new_skill / "scripts/pr_check.sh").write_text("exit 1\n", encoding="utf-8")
        # The registry already points at the replacement before the run records, and the old root has no marker.
        self.write_claude_registry(new_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")
        resolver = old_skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"

        self.run_assets(resolver, "check", code=1)
        out, err = self.run_assets(resolver, "record", "--out", str(manifest), code=1)
        self.assertIn("changed: playbooks/shipping.md", out)
        self.assertIn("changed: scripts/pr_check.sh", out)
        self.assertIn("the new root's byte-stack program", err)
        self.assertFalse(manifest.exists())

        # Recovery: record, resolve and check with the new root's program, so the gate run is the new one.
        new_resolver = new_skill / "bin/launch.sh"
        self.run_assets(new_resolver, "record", "--out", str(manifest))
        recorded = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(recorded["loaded_root"], str(new_skill))
        self.assertEqual(recorded["plugin_version"], "171f80800625")
        out, _ = self.run_assets(new_resolver, "resolve", "scripts", "pr_check.sh")
        gate = Path(out.strip().split("\t")[1])
        self.assertEqual(gate, new_skill / "scripts" / "pr_check.sh")
        self.assertEqual(subprocess.run(["/bin/sh", str(gate)]).returncode, 1)
        raw, _ = self.run_assets(new_resolver, "check", "--manifest", str(manifest), "--json", code=0)
        self.assertEqual(json.loads(raw)["drifts"], [])

        # A later update replaces the recorded root and is new drift again.
        newer_plugin, _ = self.make_plugin_root(claude_cache, "2b1f3c4d5e6f", shipping_text="Newer.\n")
        self.write_claude_registry(newer_plugin, "2b1f3c4d5e6f", "2b1f3c4d5e6f0000000000000000000000000000")
        raw, _ = self.run_assets(resolver, "check", "--manifest", str(manifest), "--json", code=1)
        self.assertEqual([d["version"] for d in json.loads(raw)["drifts"]], ["2b1f3c4d5e6f"])

    def test_orphaned_root_recovers_from_the_new_root_and_identical_copy_records_clean(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        _, old_skill = self.make_plugin_root(claude_cache, "ba7edf0e1622", shipping_text="Old.\n", orphaned=True)
        new_plugin, new_skill = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="New.\n", include_pr_check=True)
        self.write_claude_registry(new_plugin, "171f80800625", "171f808006254814a8a77f69aeaa0a065afb9bb9")
        resolver = old_skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"
        self.run_assets(resolver, "record", "--out", str(manifest), code=1)
        self.run_assets(new_skill / "bin/launch.sh", "record", "--out", str(manifest))
        self.run_assets(resolver, "check", "--manifest", str(manifest), code=0)
        newer_plugin, _ = self.make_plugin_root(claude_cache, "2b1f3c4d5e6f", shipping_text="Newer.\n")
        self.write_claude_registry(newer_plugin, "2b1f3c4d5e6f", "2b1f3c4d5e6f0000000000000000000000000000")
        self.run_assets(resolver, "check", "--manifest", str(manifest), code=1)

        # Identical assets at another path, with no orphan marker, record and check clean without the flag.
        same_plugin, _ = self.make_plugin_root(claude_cache, "3c4d5e6f7a8b", shipping_text="Same.\n")
        _, same_old_skill = self.make_plugin_root(claude_cache, "4d5e6f7a8b9c", shipping_text="Same.\n")
        self.write_claude_registry(same_plugin, "3c4d5e6f7a8b", "3c4d5e6f7a8b0000000000000000000000000000")
        same_resolver = same_old_skill / "bin/launch.sh"
        self.run_assets(same_resolver, "record", "--out", str(manifest))
        self.run_assets(same_resolver, "check", "--manifest", str(manifest), code=0)
        # Once that identical copy is orphaned, recording from the current install recovers.
        (same_old_skill.parents[1] / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
        self.run_assets(same_resolver, "check", "--manifest", str(manifest), code=1)
        self.run_assets(same_plugin / "skills" / "bmode" / "bin/launch.sh", "record", "--out", str(manifest))
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["loaded_root"],
                         str(same_plugin / "skills" / "bmode"))
        self.run_assets(same_resolver, "check", "--manifest", str(manifest), code=0)

    def test_project_scope_install_wins_over_a_user_scope_record_of_the_loaded_root(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        old_plugin, old_skill = self.make_plugin_root(claude_cache, "ba7edf0e1622", shipping_text="Old.\n")
        new_plugin, new_skill = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="New.\n")
        registry = {"version": 2, "plugins": {"byte-stack@josh-skills": [
            {"scope": "user", "installPath": str(old_plugin), "version": "ba7edf0e1622"},
            {"scope": "local", "installPath": str(new_plugin), "version": "171f80800625", "projectPath": str(self.run_dir)},
        ]}}
        (self.claude_dir / "plugins").mkdir(parents=True, exist_ok=True)
        (self.claude_dir / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
        resolver = old_skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"

        # In the project, its own install applies, so the user-scope record of the loaded root does not count.
        raw, _ = self.run_assets(resolver, "check", "--json", code=1)
        self.assertEqual([d["version"] for d in json.loads(raw)["drifts"]], ["171f80800625"])
        self.run_assets(resolver, "record", "--out", str(manifest), code=1)
        self.assertFalse(manifest.exists())
        # The project's own root records, and the user-scope root is reported but not new.
        new_resolver = new_skill / "bin/launch.sh"
        self.run_assets(new_resolver, "record", "--out", str(manifest))
        raw, _ = self.run_assets(new_resolver, "check", "--manifest", str(manifest), "--json", code=0)
        self.assertEqual([k["version"] for k in json.loads(raw)["known"]], ["ba7edf0e1622"])
        # In another project the user-scope record applies: the loaded root is current and records.
        other = self.temp / "other"
        other.mkdir()
        self.run_assets(resolver, "record", "--out", str(other / "manifest.json"), cwd=other)
        self.run_assets(resolver, "check", "--manifest", str(other / "manifest.json"), cwd=other, code=0)

    def test_project_install_selection_follows_the_session_project_from_a_sibling_worktree(self):
        claude_cache = self.claude_dir / "plugins" / "cache" / "josh-skills" / "byte-stack"
        old_plugin, old_skill = self.make_plugin_root(claude_cache, "ba7edf0e1622", shipping_text="Old.\n")
        resolver = old_skill / "bin/launch.sh"
        self.write_claude_registry(old_plugin, "ba7edf0e1622", None)
        self.run_assets(resolver, "record", "--out", str(self.run_dir / "manifest.json"))
        # A project-scope update for the session project supersedes the loaded user-scope root.
        new_plugin, _ = self.make_plugin_root(claude_cache, "171f80800625", shipping_text="New.\n")
        registry = json.loads((self.claude_dir / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
        registry["plugins"]["byte-stack@josh-skills"].append(
            {"scope": "local", "installPath": str(new_plugin), "version": "171f80800625", "projectPath": str(self.run_dir)})
        (self.claude_dir / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")
        sibling = self.temp / "run-wt"
        sibling.mkdir()
        manifest = sibling / "manifest.json"
        # Without the session project, the sibling sees only the user-scope record and records the update as known.
        self.run_assets(resolver, "record", "--out", str(manifest), cwd=sibling)
        raw, _ = self.run_assets(resolver, "check", "--manifest", str(manifest), "--project", str(self.run_dir),
                                 "--json", cwd=sibling, code=1)
        self.assertEqual([d["version"] for d in json.loads(raw)["drifts"]], ["171f80800625"])
        self.run_assets(resolver, "record", "--out", str(manifest), "--project", str(self.run_dir), cwd=sibling, code=1)
        project_env = {**self.base_env, "CLAUDE_PROJECT_DIR": str(self.run_dir)}
        self.run_assets(resolver, "check", "--manifest", str(manifest), cwd=sibling, env=project_env, code=1)

    @unittest.skipIf(os.geteuid() == 0, "root reads unreadable directories")
    def test_unreadable_asset_directory_is_unknown_in_record_and_check(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        resolver = skill / "bin/launch.sh"
        opaque = skill / "scripts" / "internal"
        opaque.mkdir(parents=True)
        (opaque / "gate.py").write_text("print('gate')\n", encoding="utf-8")
        manifest = self.run_dir / "manifest.json"
        self.addCleanup(opaque.chmod, 0o700)

        opaque.chmod(0)
        _, err = self.run_assets(resolver, "record", "--out", str(manifest), code=2)
        self.assertIn("assets record: Permission denied", err)
        self.assertFalse(manifest.exists())
        _, err = self.run_assets(resolver, "check", code=2)
        self.assertIn("assets check: Permission denied", err)

        opaque.chmod(0o700)
        self.run_assets(resolver, "record", "--out", str(manifest))
        self.assertIn("scripts/internal/gate.py", json.loads(manifest.read_text(encoding="utf-8"))["files"])
        opaque.chmod(0)
        _, err = self.run_assets(resolver, "check", "--manifest", str(manifest), code=2)
        self.assertIn("assets check: Permission denied", err)

    def test_missing_recorded_root_without_replacement_is_unknown(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        survivor_plugin, survivor = self.make_plugin_root(self.temp / "survivor", "2.4.0")
        manifest = self.run_dir / "manifest.json"
        self.run_assets(skill / "bin/launch.sh", "record", "--out", str(manifest))
        shutil.rmtree(skill.parents[1])
        _, err = self.run_assets(survivor / "bin/launch.sh", "check", "--manifest", str(manifest), code=2)
        self.assertEqual(err, "assets check: recorded skill root is missing and no current install of its plugin replaces it\n")

        # A source-checkout manifest skips discovery, so a removed checkout root is unknown too.
        src_repo = self.temp / "src-repo"
        subprocess.run(["git", "init", "-q", str(src_repo)], check=True)
        src_skill = src_repo / "plugins" / "byte-stack" / "skills" / "bmode"
        shutil.copytree(SKILLS / "bmode", src_skill)
        self.run_assets(src_skill / "bin/launch.sh", "record", "--out", str(manifest))
        shutil.rmtree(src_repo)
        _, err = self.run_assets(survivor / "bin/launch.sh", "check", "--manifest", str(manifest), code=2)
        self.assertIn("recorded skill root is missing", err)

    def test_asset_validation_errors_print_fixed_text(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        resolver = skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"
        self.run_assets(resolver, "record", "--out", str(manifest))
        link = skill / "references/fixture-marker-RVJS51"
        link.symlink_to(skill / "bin/launch.sh")
        for argv in (("record", "--out", str(self.run_dir / "other.json")), ("check",),
                     ("check", "--manifest", str(manifest))):
            with self.subTest(argv=argv):
                _, err = self.run_assets(resolver, *argv, code=2)
                self.assertNotIn("RVJS51", err)
                self.assertIn("skill asset tree", err)

    def test_watched_symlink_retarget_is_detected(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        rules_v1, rules_v2, agents = self.temp / "rules-v1", self.temp / "rules-v2", self.temp / "AGENTS.md"
        rules_v1.write_text("Rule v1\n", encoding="utf-8")
        rules_v2.write_text("Rule v2\n", encoding="utf-8")
        agents.symlink_to(rules_v1)
        manifest = self.run_dir / "manifest.json"
        self.run_assets(skill / "bin/launch.sh", "record", "--out", str(manifest), "--watch", str(agents))
        agents.unlink()
        agents.symlink_to(rules_v2)
        raw, _ = self.run_assets(skill / "bin/launch.sh", "check", "--manifest", str(manifest), "--json", code=1)
        self.assertEqual(json.loads(raw)["watched"], [{"path": str(agents), "status": "changed"}])

    @unittest.skipIf(os.geteuid() == 0, "root reads unreadable directories")
    def test_unreadable_scan_subtree_is_unknown(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        hidden = self.run_dir / "hidden"
        hidden.mkdir()
        (hidden / "pinned.sh").write_text("ASSET=~/.claude/plugins/cache/m/byte-stack/2.4.0/x\n", encoding="utf-8")
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o700)
        _, err = self.run_assets(skill / "bin/launch.sh", "check", "--scan", str(self.run_dir), code=2)
        self.assertIn("assets check: Permission denied", err)

    def test_malformed_manifest_fields_and_usage_errors_exit_2_with_fixed_text(self):
        _, skill = self.make_plugin_root(self.temp / "standalone", "2.4.0")
        resolver = skill / "bin/launch.sh"
        manifest = self.run_dir / "manifest.json"
        good = {"schema_version": 1, "loaded_root": str(skill), "files": {}}
        for field, value in (("plugin_root", 5), ("host", []), ("source_checkout", "yes"),
                             ("installs", {"x": {"files": 3}}), ("watched", {"a": 1})):
            with self.subTest(field=field):
                manifest.write_text(json.dumps({**good, field: value}), encoding="utf-8")
                _, err = self.run_assets(resolver, "check", "--manifest", str(manifest), code=2)
                self.assertNotIn("Traceback", err)
        for argv in (("check", "--not-an-option-RVJS51"), ("record", "--watch", "x-RVJS51"), ("--cwd", ".", "check", "x-RVJS51"),
                     ("root", "--not-an-option-RVJS51"), ("root", "x-RVJS51")):
            with self.subTest(argv=argv):
                _, err = self.run_assets(resolver, *argv, code=2)
                self.assertNotIn("RVJS51", err)
                self.assertIn("usage error", err)


class ExpandPlaybookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.local = self.repo / ".byte-stack"
        self.selective = self.temp / "selective/skills/bmode"
        shutil.copytree(SKILLS / "bmode", self.selective)

    def run_assets(self, resolver, *args, cwd=None, code=0, env=None):
        result = subprocess.run(
            ["/bin/sh", str(resolver), "byte-stack", "assets", *args],
            cwd=cwd or self.repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result.stdout, result.stderr

    def test_expand_full_install_strict_and_investigation_read_only(self):
        resolver = SKILLS / "bmode/bin/launch.sh"
        out, _ = self.run_assets(resolver, "expand", "playbooks", "refactoring", "--strict")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"bundled\t{SKILLS / 'bmode/playbooks/refactoring.md'}")
        rows = [line.split("\t") for line in lines[1:]]
        by_ref = {row[1]: row for row in rows}
        self.assertEqual(by_ref["blast-radius"][0], "skills")
        self.assertEqual(by_ref["blast-radius"][2], "installed")
        self.assertEqual(Path(by_ref["blast-radius"][3]), SKILLS / "blast-radius/SKILL.md")
        self.assertEqual(by_ref["principle-laziness-protocol"][0], "principles")
        self.assertEqual(by_ref["principle-laziness-protocol"][2], "installed")
        self.assertEqual(
            Path(by_ref["principle-laziness-protocol"][3]),
            SKILLS / "bmode/references/principles/principle-laziness-protocol.md",
        )
        self.assertEqual(by_ref["arch-skills:state-machine-audit"][0], "optional-companions")
        self.assertEqual(by_ref["arch-skills:state-machine-audit"][2], "installed")
        self.assertTrue(Path(by_ref["arch-skills:state-machine-audit"][3]).is_file())

        # Adding .md gives identical output.
        out_md, _ = self.run_assets(resolver, "expand", "playbooks", "refactoring.md", "--strict")
        self.assertEqual(out_md, out)

        # Investigation declares its read-only skill and number-check principle.
        inv_out, _ = self.run_assets(resolver, "expand", "playbooks", "investigation")
        inv_rows = [line.split("\t") for line in inv_out.splitlines()[1:]]
        inv_by_ref = {row[1]: row for row in inv_rows}
        self.assertEqual(set(inv_by_ref), {"unslop", "principle-explain-the-number"})
        self.assertEqual(inv_by_ref["principle-explain-the-number"][0], "principles")
        self.assertEqual(inv_by_ref["principle-explain-the-number"][2], "installed")
        self.assertEqual(
            Path(inv_by_ref["principle-explain-the-number"][3]),
            SKILLS / "bmode/references/principles/principle-explain-the-number.md",
        )

    def test_expand_selective_install_fallback_and_strict_failure(self):
        resolver = self.selective / "bin/launch.sh"
        out, _ = self.run_assets(resolver, "expand", "playbooks", "refactoring")
        lines = out.splitlines()
        self.assertEqual(lines[0], f"bundled\t{self.selective / 'playbooks/refactoring.md'}")
        rows = [line.split("\t") for line in lines[1:]]
        self.assertTrue(rows)
        # bmode bundles the principles. Everything else is another skill, and none is installed beside it.
        for row in rows:
            if row[0] == "principles":
                self.assertEqual(row[2:], ["installed", str(self.selective / f"references/principles/{row[1]}.md")])
            else:
                self.assertEqual(row[2:], ["missing"], row)
        self.assertEqual({row[0] for row in rows}, {"skills", "principles", "optional-companions"})

        inv_out, _ = self.run_assets(resolver, "expand", "playbooks", "investigation")
        self.assertEqual(inv_out.splitlines()[0], f"bundled\t{self.selective / 'playbooks/investigation.md'}")

        strict_out, strict_err = self.run_assets(resolver, "expand", "playbooks", "refactoring", "--strict", code=1)
        self.assertIn("blast-radius\tmissing", strict_out)
        self.assertIn("missing declared skill(s):", strict_err)
        self.assertIn("blast-radius", strict_err)

    def test_expand_without_frontmatter_empty_scalars_and_unknown_key(self):
        resolver = SKILLS / "bmode/bin/launch.sh"
        playbooks_dir = self.local / "playbooks"
        playbooks_dir.mkdir(parents=True)
        plain = playbooks_dir / "plain.md"
        plain.write_text("# Plain\n\nUse when: Run a plain playbook without frontmatter.\n\nStep one.\n", encoding="utf-8")
        empty_fm = playbooks_dir / "empty-fm.md"
        empty_fm.write_text(
            "---\nskills:\nprinciples:\noptional-companions:\n---\n\n"
            "# Empty frontmatter\n\nUse when: Run a playbook with blank metadata.\n\nStep one.\n",
            encoding="utf-8",
        )
        listed = self.run_assets(resolver, "list-playbooks")[0]
        self.assertIn("plain.md\tRun a plain playbook without frontmatter.\trepo", listed)
        self.assertIn("empty-fm.md\tRun a playbook with blank metadata.\trepo", listed)
        for key, path in (("plain", plain), ("empty-fm", empty_fm)):
            with self.subTest(key=key):
                self.assertEqual(self.run_assets(resolver, "resolve", "playbooks", key)[0].strip(), f"repo\t{path}")
                self.assertEqual(self.run_assets(resolver, "expand", "playbooks", key, "--strict")[0].strip(), f"repo\t{path}")
        _, err = self.run_assets(resolver, "expand", "playbooks", "missing-playbook", code=1)
        self.assertIn("unknown playbooks key. Available: ", err)

    def test_expand_rejects_hostile_skill_refs_and_symlinks(self):
        resolver = SKILLS / "bmode/bin/launch.sh"
        playbooks_dir = self.local / "playbooks"
        playbooks_dir.mkdir(parents=True)
        bad = playbooks_dir / "bad.md"
        hostile_values = (
            "../outside",
            "a/b",
            "a:b:c",
            "how, , blast-radius",
            "how;echo RVJS51",
            "how|cat",
            "UPPER",
            ":slug",
            "plugin:",
        )
        for value in hostile_values:
            with self.subTest(value=value):
                bad.write_text(
                    f'---\nskills: "{value}"\n---\n\n# Bad\n\nUse when: Test hostile refs.\n\nBody.\n',
                    encoding="utf-8",
                )
                _, err = self.run_assets(resolver, "expand", "playbooks", "bad", code=2)
                self.assertIn("invalid skill name in frontmatter", err)
                self.assertNotIn("RVJS51", err)

        # Symlinked sibling skill in a selective install is reported as missing, not exit 2.
        outside_skill = self.temp / "outside-skill"
        outside_skill.mkdir()
        (outside_skill / "SKILL.md").write_text("---\nname: unslop\ndescription: x\n---\n", encoding="utf-8")
        (self.selective.parent / "unslop").symlink_to(outside_skill, target_is_directory=True)
        out, _ = self.run_assets(self.selective / "bin/launch.sh", "expand", "playbooks", "investigation", code=0)
        self.assertIn("skills\tunslop\tmissing", out.splitlines())
        self.assertNotIn(str(outside_skill), out)
        strict_out, strict_err = self.run_assets(
            self.selective / "bin/launch.sh", "expand", "playbooks", "investigation", "--strict", code=1
        )
        self.assertIn("skills\tunslop\tmissing", strict_out.splitlines())
        self.assertIn("missing declared skill(s):", strict_err)
        self.assertIn("unslop", strict_err)

        # A regular file where a sibling skill directory is expected is also reported as missing.
        (self.selective.parent / "how").write_text("not a dir\n", encoding="utf-8")
        out_file, _ = self.run_assets(self.selective / "bin/launch.sh", "expand", "playbooks", "refactoring", code=0)
        self.assertIn("skills\thow\tmissing", out_file.splitlines())

        # A principle without its card is missing, also when a skill folder has its name.
        card = self.selective / "references/principles/principle-experience-first.md"
        card.unlink()
        old_skill = self.selective.parent / "principle-experience-first"
        old_skill.mkdir()
        (old_skill / "SKILL.md").write_text("# Old\n", encoding="utf-8")
        out_card, _ = self.run_assets(self.selective / "bin/launch.sh", "expand", "playbooks", "visual-parity", code=0)
        self.assertIn("principles\tprinciple-experience-first\tmissing", out_card.splitlines())

        # A symlinked card fails instead of being followed.
        card.symlink_to(old_skill / "SKILL.md")
        _, card_err = self.run_assets(self.selective / "bin/launch.sh", "expand", "playbooks", "visual-parity", code=2)
        self.assertIn("symlink in asset path", card_err)

        # A symlink in the playbook's own path still exits 2 through resolve.
        outside_pb = self.temp / "outside-pb.md"
        outside_pb.write_text("# Outside\n\nUse when: Test symlinked playbook.\n\nBody.\n", encoding="utf-8")
        (playbooks_dir / "linked.md").symlink_to(outside_pb)
        _, link_err = self.run_assets(resolver, "expand", "playbooks", "linked", code=2)
        self.assertIn("symlink in asset path", link_err)

    def test_expand_cross_plugin_claude_and_codex_caches(self):
        claude_dir = self.temp / "claude"
        codex_dir = self.temp / "codex"
        env = {
            **{k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"},
            "HOME": str(self.temp / "home"),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(codex_dir),
            "GEMINI_HOME": str(self.temp / "gemini"),
        }
        (self.temp / "home").mkdir()

        # Claude Code cache layout with separate arch-skills install in installed_plugins.json.
        c_bmode_plugin = claude_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", c_bmode_plugin / "skills/bmode")
        shutil.copytree(SKILLS / "how", c_bmode_plugin / "skills/how")
        shutil.copytree(SKILLS / "blast-radius", c_bmode_plugin / "skills/blast-radius")
        (c_bmode_plugin / ".claude-plugin").mkdir(parents=True)
        (c_bmode_plugin / ".claude-plugin/plugin.json").write_text('{"name":"byte-stack"}', encoding="utf-8")

        c_arch_plugin = claude_dir / "plugins/cache/josh-skills/arch-skills/1.0.0"
        c_arch_skill = c_arch_plugin / "skills/state-machine-audit/SKILL.md"
        c_arch_skill.parent.mkdir(parents=True)
        c_arch_skill.write_text("---\nname: state-machine-audit\ndescription: x\n---\n", encoding="utf-8")
        reg = {
            "version": 2,
            "plugins": {
                "arch-skills@josh-skills": [
                    {"scope": "user", "installPath": str(c_arch_plugin), "version": "1.0.0"}
                ]
            },
        }
        (claude_dir / "plugins/installed_plugins.json").write_text(json.dumps(reg), encoding="utf-8")

        out, _ = self.run_assets(
            c_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn(f"optional-companions\tarch-skills:state-machine-audit\tinstalled\t{c_arch_skill}", out)

        # Codex cache layout with sibling arch-skills cache entry.
        x_bmode_plugin = codex_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", x_bmode_plugin / "skills/bmode")
        (x_bmode_plugin / ".codex-plugin").mkdir(parents=True)
        (x_bmode_plugin / ".codex-plugin/plugin.json").write_text('{"name":"byte-stack","version":"1.0.0"}', encoding="utf-8")

        x_arch_plugin = codex_dir / "plugins/cache/josh-skills/arch-skills/1.0.0"
        x_arch_skill = x_arch_plugin / "skills/state-machine-audit/SKILL.md"
        x_arch_skill.parent.mkdir(parents=True)
        x_arch_skill.write_text("---\nname: state-machine-audit\ndescription: x\n---\n", encoding="utf-8")

        out_x, _ = self.run_assets(
            x_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn(f"optional-companions\tarch-skills:state-machine-audit\tinstalled\t{x_arch_skill}", out_x)

        # Orphaned Codex companion is skipped and reported as missing.
        (x_arch_plugin / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
        out_orph, _ = self.run_assets(
            x_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn("optional-companions\tarch-skills:state-machine-audit\tmissing", out_orph)

    def test_expand_codex_cache_picks_highest_numeric_version_over_string_order_and_hashes(self):
        codex_dir = self.temp / "codex-ver"
        home_dir = self.temp / "home-ver"
        home_dir.mkdir()
        env = {
            **{k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"},
            "HOME": str(home_dir),
            "CLAUDE_CONFIG_DIR": str(self.temp / "claude-ver"),
            "CODEX_HOME": str(codex_dir),
            "GEMINI_HOME": str(self.temp / "gemini-ver"),
        }
        bmode_plugin = codex_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", bmode_plugin / "skills/bmode")
        (bmode_plugin / ".codex-plugin").mkdir(parents=True)
        (bmode_plugin / ".codex-plugin/plugin.json").write_text('{"name":"byte-stack","version":"1.0.0"}', encoding="utf-8")

        arch_cache = codex_dir / "plugins/cache/josh-skills/arch-skills"
        for ver in ("1.9.0", "1.10.0", "ffffffff", "2.0.0"):
            skill_md = arch_cache / ver / "skills/state-machine-audit/SKILL.md"
            skill_md.parent.mkdir(parents=True)
            skill_md.write_text(f"---\nname: state-machine-audit\ndescription: {ver}\n---\n", encoding="utf-8")
        # Orphaned 2.0.0, symlinked 3.0.0, and symlinked skills under 4.0.0 must all be skipped.
        (arch_cache / "2.0.0/.orphaned_at").write_text("1733350036974", encoding="utf-8")
        outside = self.temp / "outside-codex-plugin"
        (outside / "skills/state-machine-audit").mkdir(parents=True)
        (outside / "skills/state-machine-audit/SKILL.md").write_text("---\nname: state-machine-audit\n---\n", encoding="utf-8")
        (arch_cache / "3.0.0").symlink_to(outside, target_is_directory=True)
        (arch_cache / "4.0.0").mkdir(parents=True)
        (arch_cache / "4.0.0/skills").symlink_to(outside / "skills", target_is_directory=True)

        expected = arch_cache / "1.10.0/skills/state-machine-audit/SKILL.md"
        out, _ = self.run_assets(bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env)
        self.assertIn(f"optional-companions\tarch-skills:state-machine-audit\tinstalled\t{expected}", out)

        # Once numeric versions are orphaned, the non-numeric commit hash directory is used.
        (arch_cache / "1.10.0/.orphaned_at").write_text("1733350036974", encoding="utf-8")
        (arch_cache / "1.9.0/.orphaned_at").write_text("1733350036974", encoding="utf-8")
        expected_hash = arch_cache / "ffffffff/skills/state-machine-audit/SKILL.md"
        out_hash, _ = self.run_assets(
            bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn(f"optional-companions\tarch-skills:state-machine-audit\tinstalled\t{expected_hash}", out_hash)

    def test_expand_handles_corrupt_or_unreadable_claude_registry_without_cli_fallback(self):
        claude_dir = self.temp / "claude-bad"
        home_dir = self.temp / "home-bad"
        fake_bin = self.temp / "fake-bin"
        marker = self.temp / "claude-invoked"
        home_dir.mkdir()
        fake_bin.mkdir()
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n", encoding="utf-8")
        fake_claude.chmod(0o755)
        env = {
            **{k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"},
            "HOME": str(home_dir),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(self.temp / "codex-bad"),
            "GEMINI_HOME": str(self.temp / "gemini-bad"),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }
        c_bmode_plugin = claude_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", c_bmode_plugin / "skills/bmode")
        (c_bmode_plugin / ".claude-plugin").mkdir(parents=True)
        (c_bmode_plugin / ".claude-plugin/plugin.json").write_text('{"name":"byte-stack"}', encoding="utf-8")

        reg_path = claude_dir / "plugins/installed_plugins.json"
        reg_path.write_text("{corrupt json", encoding="utf-8")
        out_corrupt, _ = self.run_assets(
            c_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn("optional-companions\tarch-skills:state-machine-audit\tmissing", out_corrupt.splitlines())
        self.assertFalse(marker.exists())

        # An unreadable registry (directory in place of the JSON file) must stay missing without invoking claude.
        reg_path.unlink()
        reg_path.mkdir()
        out_unreadable, _ = self.run_assets(
            c_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn("optional-companions\tarch-skills:state-machine-audit\tmissing", out_unreadable.splitlines())
        self.assertFalse(marker.exists())

        # A registry with bytes that are not valid UTF-8 must stay missing without invoking claude.
        reg_path.rmdir()
        reg_path.write_bytes(b'{"plugins": {"\xff\xfe": []}}')
        out_bad_utf8, _ = self.run_assets(
            c_bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn("optional-companions\tarch-skills:state-machine-audit\tmissing", out_bad_utf8.splitlines())
        self.assertFalse(marker.exists())

    @unittest.skipIf(os.geteuid() == 0, "root reads unreadable directories")
    def test_expand_codex_unreadable_companion_dir_in_other_marketplace_is_missing(self):
        codex_dir = self.temp / "codex-unreadable"
        home_dir = self.temp / "home-unreadable"
        home_dir.mkdir()
        env = {
            **{k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"},
            "HOME": str(home_dir),
            "CLAUDE_CONFIG_DIR": str(self.temp / "claude-unreadable"),
            "CODEX_HOME": str(codex_dir),
            "GEMINI_HOME": str(self.temp / "gemini-unreadable"),
        }
        bmode_plugin = codex_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", bmode_plugin / "skills/bmode")
        (bmode_plugin / ".codex-plugin").mkdir(parents=True)
        (bmode_plugin / ".codex-plugin/plugin.json").write_text('{"name":"byte-stack","version":"1.0.0"}', encoding="utf-8")

        arch_skill = codex_dir / "plugins/cache/josh-skills/arch-skills/1.0.0/skills/state-machine-audit/SKILL.md"
        arch_skill.parent.mkdir(parents=True)
        arch_skill.write_text("---\nname: state-machine-audit\ndescription: x\n---\n", encoding="utf-8")

        blocked = codex_dir / "plugins/cache/other-marketplace/arch-skills"
        blocked.mkdir(parents=True)
        blocked.chmod(0o000)
        self.addCleanup(blocked.chmod, 0o755)

        out, _ = self.run_assets(
            bmode_plugin / "skills/bmode/bin/launch.sh", "expand", "playbooks", "refactoring", env=env
        )
        self.assertIn("optional-companions\tarch-skills:state-machine-audit\tmissing", out.splitlines())

    def test_discover_codex_installs_keeps_byte_stack_with_symlinked_skills_dir(self):
        codex_dir = self.temp / "codex-symlink-skills"
        v1 = codex_dir / "plugins/cache/josh-skills/byte-stack/1.0.0"
        shutil.copytree(SKILLS / "bmode", v1 / "skills/bmode")

        real_skills = self.temp / "real-byte-stack-skills"
        shutil.copytree(SKILLS / "bmode", real_skills / "bmode")
        v2 = codex_dir / "plugins/cache/josh-skills/byte-stack/2.0.0"
        v2.mkdir(parents=True)
        (v2 / "skills").symlink_to(real_skills, target_is_directory=True)

        env = {**os.environ, "HOME": str(self.temp), "CLAUDE_CONFIG_DIR": str(self.temp / "claude"),
               "CODEX_HOME": str(codex_dir), "GEMINI_HOME": str(self.temp / "gemini-symlink-skills")}
        manifest = self.temp / "manifest.json"
        self.run_assets(v1 / "skills/bmode/bin/launch.sh", "record", "--out", str(manifest), env=env)
        self.assertEqual(self.run_assets(v1 / "skills/bmode/bin/launch.sh", "check", "--manifest", str(manifest), env=env)[1], "")
        # The second install counts: a change in it is drift.
        with (real_skills / "bmode/SKILL.md").open("a", encoding="utf-8") as skill:
            skill.write("changed\n")
        raw, _ = self.run_assets(v1 / "skills/bmode/bin/launch.sh", "check", "--manifest", str(manifest), "--json", env=env, code=1)
        self.assertEqual([drift["version"] for drift in json.loads(raw)["drifts"]], ["2.0.0"])

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root can read every file")
    def test_list_and_resolve_do_not_read_sibling_skills(self):
        launch = self.selective / "bin/launch.sh"
        sibling = self.selective.parent / "how/SKILL.md"
        sibling.parent.mkdir()
        sibling.write_text("---\nname: how\ndescription: x\n---\n", encoding="utf-8")
        commands = (("list-playbooks",), ("resolve", "playbooks", "refactoring"))
        before = [self.run_assets(launch, *command) for command in commands]
        sibling.parent.chmod(0)
        self.addCleanup(sibling.parent.chmod, 0o700)
        self.assertEqual([self.run_assets(launch, *command) for command in commands], before)


if __name__ == "__main__":
    unittest.main()
