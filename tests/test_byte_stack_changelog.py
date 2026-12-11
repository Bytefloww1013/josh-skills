"""Run from any directory with python3 tests/test_byte_stack_changelog.py.

Covers plugins/byte-stack/CHANGELOG.md format rules (including synthetic negative cases) and
plugins/byte-stack/scripts/update_changelog.py (new entries, prepending, idempotency, combined
bullets, version ordering, skipping non-byte-stack and unmerged PRs, refusing an 11th bullet,
offline and fake-gh modes, and fixed-text boundary validation). Never touches the network.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = ROOT / "plugins/byte-stack/CHANGELOG.md"
SCRIPT = ROOT / "plugins/byte-stack/scripts/update_changelog.py"
BS_FILE = "plugins/byte-stack/README.md"


def load_script():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("update_changelog_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


updater = load_script()

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CALLS"
if [ -n "$FAKE_FAIL" ]; then
  echo "$FAKE_FAIL" >&2
  exit 1
fi
cat "$FAKE_PR"
"""


class RealChangelogFormatTests(unittest.TestCase):
    def test_real_changelog_follows_format_and_has_1_0_0_entry(self):
        self.assertTrue(CHANGELOG.is_file(), f"missing {CHANGELOG}")
        _, sections = updater.parse_changelog(CHANGELOG.read_text(encoding="utf-8"))
        self.assertIn("1.0.0", [version for version, _ in sections])
        for pr_num in (98, 99, 109, 110):
            self.assertEqual(updater.find_recorded_pr(sections, pr_num), "1.0.0")


class UpdateChangelogScriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.changelog = self.tmp / "CHANGELOG.md"
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        fake_gh = self.bin_dir / "gh"
        fake_gh.write_text(FAKE_GH, encoding="utf-8")
        fake_gh.chmod(0o755)
        self.calls = self.tmp / "gh_calls.log"
        self.pr_json = self.tmp / "pr.json"
        self.env = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_CALLS": str(self.calls),
            "FAKE_PR": str(self.pr_json),
        }
        self.env.pop("FAKE_FAIL", None)

    def run_script(self, *args, changelog=None, env=None):
        argv = [sys.executable, "-I", str(SCRIPT), *args]
        if changelog is not False:
            argv.extend(["--changelog", str(changelog or self.changelog)])
        return subprocess.run(argv, env=env or self.env, capture_output=True, text=True, timeout=30)

    def run_offline(self, pr, version, title, files=(BS_FILE,), changelog=None):
        return self.run_script(str(pr), version, "--title", title, "--files", *files, changelog=changelog)

    def write_fake_pr(self, title, files, state="MERGED"):
        payload = {"title": title, "files": [{"path": p} for p in files], "state": state}
        self.pr_json.write_text(json.dumps(payload), encoding="utf-8")

    def test_new_entry_prepend_new_version_and_existing_older_version(self):
        steps = (
            (10, "1.0.0", "feat(byte-stack): add stripped-context review packets",
             ("plugins/byte-stack/skills/council-review/SKILL.md",)),
            (11, "1.0.0", "fix(byte-stack): validate cited principle slugs in check-report.py",
             ("plugins/byte-stack/hooks/claims-guard.py",)),
            (12, "1.1.0", "feat(byte-stack): strip author context from implementor briefs",
             ("plugins/byte-stack/skills/bmode/references/briefs/fill-brief.py",)),
            # Existing version below a newer entry still receives new bullets.
            (13, "1.0.0", "fix(byte-stack): update manifest defaults to 1.0.0", (BS_FILE,)),
        )
        for pr, version, title, files in steps:
            res = self.run_offline(pr, version, title, files=files)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        _, sections = updater.parse_changelog(self.changelog.read_text(encoding="utf-8"))
        self.assertEqual([v for v, _ in sections], ["1.1.0", "1.0.0"])
        self.assertEqual(sections[0][1], ["- Strip author context from implementor briefs. <!-- #12 -->"])
        self.assertEqual(
            sections[1][1],
            [
                "- Update manifest defaults to 1.0.0. <!-- #13 -->",
                "- Validate cited principle slugs in check-report.py. <!-- #11 -->",
                "- Add stripped-context review packets. <!-- #10 -->",
            ],
        )
        self.assertFalse(self.calls.exists(), "offline mode must not call gh")

    def test_title_to_sentence_conversions(self):
        cases = (
            (1, "feat(byte-stack): add X", "Add X."),
            (2, "fix(byte-stack): fix the claims gate", "Fix the claims gate."),
            (3, "fix(byte-stack): change the reviewer brief so probe scripts take the checkout path",
             "Change the reviewer brief so probe scripts take the checkout path."),
            (4, "fix(byte-stack): keep private names out of the handoff guard",
             "Keep private names out of the handoff guard."),
            (5, "feat(byte-stack)!: drop legacy format", "Drop legacy format."),
            (6, "refactor(byte-stack): verify hook output (#7)", "Verify hook output."),
            (7, "docs(byte-stack): document changelog format.", "Document changelog format."),
            (8, "feat(byte-stack): PR-create hook support", "PR-create hook support."),
            (9, "add support for plain titles", "Add support for plain titles."),
            (10, "docs(byte-stack): add Di\u00e1taxis guide", "Add Di\u00e1taxis guide."),
        )
        for pr_num, title, expected in cases:
            with self.subTest(title=title):
                path = self.tmp / f"cl-{pr_num}.md"
                res = self.run_offline(pr_num, "1.0.0", title, changelog=path)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                text = path.read_text(encoding="utf-8")
                updater.parse_changelog(text)
                self.assertIn(f"- {expected} <!-- #{pr_num} -->", text)

    def test_idempotency_and_file_mode_preservation(self):
        first = self.run_offline(42, "1.0.0", "feat(byte-stack): add changelog updater")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.changelog.chmod(0o644)
        before = self.changelog.read_bytes()

        for version in ("1.0.0", "1.1.0"):
            repeat = self.run_offline(42, version, "feat(byte-stack): add changelog updater")
            self.assertEqual(repeat.returncode, 0, repeat.stdout + repeat.stderr)
            self.assertIn("Unchanged", repeat.stdout)
            self.assertEqual(self.changelog.read_bytes(), before)

        updated = self.run_offline(43, "1.0.0", "fix(byte-stack): keep existing file permissions")
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertEqual(stat.S_IMODE(self.changelog.stat().st_mode), 0o644)

    def test_skips_non_byte_stack_prs(self):
        cases = (
            ("unrelated files", ("README.md", "tests/perf/scan.py")),
            ("sibling prefix hostile neighbour", ("plugins/byte-stack-extra/README.md",)),
            ("nested path hostile neighbour", ("archive/plugins/byte-stack/README.md",)),
            ("bare directory prefix hostile neighbour", ("plugins/byte-stack/",)),
            ("empty file list", ()),
        )
        for name, files in cases:
            with self.subTest(case=name):
                res = self.run_offline(50, "1.0.0", "fix(perf): adjust wait", files=files)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Skipped PR #50", res.stdout)
                self.assertFalse(self.changelog.exists())

    def test_refuses_older_new_version_without_modifying_file(self):
        seed = self.run_offline(10, "1.0.0", "feat(byte-stack): add initial entry")
        self.assertEqual(seed.returncode, 0, seed.stdout + seed.stderr)
        before = self.changelog.read_bytes()

        older = self.run_offline(11, "0.9.0", "feat(byte-stack): add old entry")
        self.assertEqual(older.returncode, 2, older.stdout + older.stderr)
        self.assertIn("version must not be older than the newest entry", older.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

    def test_refuses_eleventh_bullet_and_combined_bullets_stay_idempotent(self):
        for n in range(1, 11):
            res = self.run_offline(n, "1.0.0", f"feat(byte-stack): add item {n}")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        before = self.changelog.read_bytes()

        repeat = self.run_offline(5, "1.0.0", "feat(byte-stack): add item 5")
        self.assertEqual(repeat.returncode, 0, repeat.stdout + repeat.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

        eleventh = self.run_offline(11, "1.0.0", "feat(byte-stack): add item 11")
        self.assertEqual(eleventh.returncode, 1, eleventh.stdout + eleventh.stderr)
        self.assertIn("10 bullets", eleventh.stderr)
        self.assertIn("keep every PR number", eleventh.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

        combined = self.changelog.read_text(encoding="utf-8").replace(
            "- Add item 10. <!-- #10 -->\n- Add item 9. <!-- #9 -->\n",
            "- Add items 9 and 10. <!-- #9 #10 -->\n",
        )
        self.changelog.write_text(combined, encoding="utf-8")
        combined_bytes = self.changelog.read_bytes()

        for pr_num in (9, 10):
            rerun = self.run_offline(pr_num, "1.0.0", f"feat(byte-stack): add item {pr_num}")
            self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
            self.assertIn("Unchanged", rerun.stdout)
            self.assertEqual(self.changelog.read_bytes(), combined_bytes)

        for pr_num, version in ((11, "1.0.0"), (12, "1.1.0")):
            res = self.run_offline(pr_num, version, f"feat(byte-stack): add item {pr_num}")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            updater.parse_changelog(self.changelog.read_text(encoding="utf-8"))

    def test_combined_pr_comment_matches_whole_numbers_only(self):
        self.changelog.write_text(
            "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Add items 10 and 11. <!-- #10 #11 -->\n",
            encoding="utf-8",
        )
        res = self.run_offline(1, "1.0.0", "feat(byte-stack): add item 1")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Added", res.stdout)
        _, sections = updater.parse_changelog(self.changelog.read_text(encoding="utf-8"))
        self.assertEqual(
            sections[0][1],
            [
                "- Add item 1. <!-- #1 -->",
                "- Add items 10 and 11. <!-- #10 #11 -->",
            ],
        )

    def test_non_utf8_title_leaves_existing_changelog_unchanged(self):
        seed = self.run_offline(1, "1.0.0", "feat(byte-stack): add initial entry")
        self.assertEqual(seed.returncode, 0, seed.stdout + seed.stderr)
        before = self.changelog.read_bytes()

        res = self.run_offline(2, "1.0.0", "feat: add \udcff")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("PR title must be a single line of plain text", res.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

    def test_online_mode_uses_gh_pr_view_and_handles_skip_and_errors(self):
        self.write_fake_pr(
            "feat(byte-stack): add changelog automation",
            ["plugins/byte-stack/scripts/update_changelog.py", "tests/test_byte_stack_changelog.py"],
        )
        res = self.run_script("106", "1.1.0", "--repo", "Bytefloww1013/josh-skills")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(
            self.calls.read_text(encoding="utf-8").splitlines(),
            ["pr view 106 --json title,files,state --repo Bytefloww1013/josh-skills"],
        )
        self.assertIn("- Add changelog automation. <!-- #106 -->", self.changelog.read_text(encoding="utf-8"))

        for state in ("OPEN", "CLOSED"):
            self.write_fake_pr("feat(byte-stack): add wip", [BS_FILE], state=state)
            unmerged = self.run_script("107", "1.1.0")
            self.assertEqual(unmerged.returncode, 0, unmerged.stdout + unmerged.stderr)
            self.assertIn("Skipped PR #107", unmerged.stdout)

        self.write_fake_pr("fix(perf): tune scan", ["tests/perf/scan.py"])
        other = self.run_script("108", "1.1.0")
        self.assertEqual(other.returncode, 0, other.stdout + other.stderr)
        self.assertIn("Skipped PR #108", other.stdout)

        failed = self.run_script("109", "1.1.0", env={**self.env, "FAKE_FAIL": "gh error with SECRET_LEAK_TOKEN"})
        self.assertEqual(failed.returncode, 2)
        self.assertNotIn("SECRET_LEAK_TOKEN", failed.stdout + failed.stderr)

        self.pr_json.write_text("{not json SECRET_LEAK_TOKEN", encoding="utf-8")
        bad_json = self.run_script("110", "1.1.0")
        self.assertEqual(bad_json.returncode, 2)
        self.assertNotIn("SECRET_LEAK_TOKEN", bad_json.stdout + bad_json.stderr)

        self.pr_json.write_bytes(b"\xff\xfe")
        bad_bytes = self.run_script("111", "1.1.0")
        self.assertEqual(bad_bytes.returncode, 2, bad_bytes.stdout + bad_bytes.stderr)
        self.assertIn("gh pr view failed", bad_bytes.stderr)

        bad_bin = self.tmp / "bad_bin"
        bad_bin.mkdir()
        bad_gh = bad_bin / "gh"
        bad_gh.write_text("not a program\n", encoding="utf-8")
        bad_gh.chmod(0o755)
        unexec = self.run_script("112", "1.1.0", env={**self.env, "PATH": str(bad_bin)})
        self.assertEqual(unexec.returncode, 2, unexec.stdout + unexec.stderr)
        self.assertIn("gh pr view failed", unexec.stderr)

        empty_bin = self.tmp / "empty_bin"
        empty_bin.mkdir()
        missing = self.run_script("113", "1.1.0", env={**self.env, "PATH": str(empty_bin)})
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
        self.assertIn("gh CLI is not installed or not on PATH", missing.stderr)

    def test_bad_arguments_and_hostile_inputs_exit_nonzero_with_fixed_text(self):
        sentinel = "SECRET_LEAK_TOKEN"
        ok_files = ("--files", BS_FILE)
        cases = (
            ("zero pr", ("0", "1.0.0", "--title", "feat: add x", *ok_files)),
            ("negative pr", ("-1", "1.0.0", "--title", "feat: add x", *ok_files)),
            ("leading zero pr", ("01", "1.0.0", "--title", "feat: add x", *ok_files)),
            ("pr with newline and sentinel", (f"1\n{sentinel}", "1.0.0", "--title", "feat: add x", *ok_files)),
            ("unicode digit pr", ("1\u0662", "1.0.0", "--title", "feat: add x", *ok_files)),
            ("overlong pr", ("1" * 11, "1.0.0", "--title", "feat: add x", *ok_files)),
            ("version with v prefix", ("1", "v1.0.0", "--title", "feat: add x", *ok_files)),
            ("two-part version", ("1", "1.0", "--title", "feat: add x", *ok_files)),
            ("leading zero version", ("1", "01.0.0", "--title", "feat: add x", *ok_files)),
            ("overlong version part", ("1", f"1.0.{'1' * 10}", "--title", "feat: add x", *ok_files)),
            ("version with shell separator", ("1", f"1.0.0;{sentinel}", "--title", "feat: add x", *ok_files)),
            ("version with newline", ("1", f"1.0.0\n{sentinel}", "--title", "feat: add x", *ok_files)),
            ("files without title", ("1", "1.0.0", "--files", f"plugins/byte-stack/{sentinel}")),
            ("title without files", ("1", "1.0.0", "--title", "feat: add x")),
            ("unknown flag", ("1", "1.0.0", f"--{sentinel}")),
            ("missing version arg", ("1",)),
            ("empty title", ("1", "1.0.0", "--title", "", *ok_files)),
            ("empty conventional subject", ("1", "1.0.0", "--title", "feat(byte-stack): ", *ok_files)),
            ("trailing exclamation in title", ("1", "1.0.0", "--title", f"feat: add {sentinel}!", *ok_files)),
            ("multiline title", ("1", "1.0.0", "--title", f"feat: add x\n{sentinel}", *ok_files)),
            ("tab in title", ("1", "1.0.0", "--title", f"feat: add a\t{sentinel}", *ok_files)),
            ("line separator u2028 in title", ("1", "1.0.0", "--title", f"feat: add a\u2028{sentinel}", *ok_files)),
            ("paragraph separator u2029 in title", ("1", "1.0.0", "--title", f"feat: add a\u2029{sentinel}", *ok_files)),
            ("next line u0085 in title", ("1", "1.0.0", "--title", f"feat: add a\u0085{sentinel}", *ok_files)),
            ("non-utf8 surrogate in title", ("1", "1.0.0", "--title", "feat: add \udcff", *ok_files)),
            ("html comment in title", ("1", "1.0.0", "--title", f"feat: add x <!-- {sentinel} -->", *ok_files)),
            ("bare url in title", ("1", "1.0.0", "--title", f"feat: see https://example.com/{sentinel}", *ok_files)),
            ("markdown link in title", ("1", "1.0.0", "--title", f"feat: add [x](https://example.com/{sentinel})", *ok_files)),
            ("two sentences in title", ("1", "1.0.0", "--title", f"feat: add x. Also {sentinel}", *ok_files)),
        )
        for name, args in cases:
            with self.subTest(case=name):
                res = self.run_script(*args)
                self.assertEqual(res.returncode, 2, f"{name}: {res.stdout + res.stderr}")
                self.assertNotIn(sentinel, res.stdout + res.stderr)
                self.assertFalse(self.changelog.exists())

    def test_malformed_existing_changelog_exits_2_without_modifying_file(self):
        head = "# Changelog\n\nIntro.\n\n"
        sec = f"{head}## 1.0.0\n\n"
        eleven_bullets = "\n".join(f"- Add feature {i}. <!-- #{i} -->" for i in range(1, 12))
        cases = {
            "empty file": "",
            "missing version heading": head,
            "missing intro": "# Changelog\n\n## 1.0.0\n\n- Add X. <!-- #1 -->\n",
            "multi-line intro": "# Changelog\n\nLine one.\nLine two.\n\n## 1.0.0\n\n- Add X. <!-- #1 -->\n",
            "non-semver heading with v prefix": f"{head}## v1.0.0\n\n- Add X. <!-- #1 -->\n",
            "non-semver heading text": f"{head}## Unreleased\n\n- Add X. <!-- #1 -->\n",
            "duplicate version heading": f"{sec}- Add X. <!-- #1 -->\n\n## 1.0.0\n\n- Add Y. <!-- #2 -->\n",
            "versions out of order": f"{sec}- Add X. <!-- #1 -->\n\n## 1.1.0\n\n- Add Y. <!-- #2 -->\n",
            "zero bullets in entry": f"{head}## 1.0.0\n\n## 0.9.0\n\n- Add X. <!-- #1 -->\n",
            "empty trailing section": f"{head}## 1.0.0\n",
            "eleven bullets in entry": f"{sec}{eleven_bullets}\n",
            "indented sub-bullet": f"{sec}- Add X. <!-- #1 -->\n  - Detail.\n",
            "asterisk sub-bullet": f"{sec}- Add X. <!-- #1 -->\n* Detail.\n",
            "subheading inside entry": f"{sec}### Added\n\n- Add X. <!-- #1 -->\n",
            "summary paragraph inside entry": f"{sec}Summary text.\n\n- Add X. <!-- #1 -->\n",
            "two sentences in one bullet": f"{sec}- Add X. Fix Y. <!-- #1 -->\n",
            "exclamation then second sentence": f"{sec}- Add X! Fix Y. <!-- #1 -->\n",
            "missing trailing period": f"{sec}- Add X <!-- #1 -->\n",
            "double period at end": f"{sec}- Add X.. <!-- #1 -->\n",
            "markdown link": f"{sec}- Add [X](https://example.com). <!-- #1 -->\n",
            "reference link": f"{sec}- Add [X][1]. <!-- #1 -->\n",
            "bare url": f"{sec}- Add https://example.com. <!-- #1 -->\n",
            "autolink": f"{sec}- Add <https://example.com>. <!-- #1 -->\n",
            "missing pr comment": f"{sec}- Add X.\n",
            "padded bullet": f"{sec}-  Add X. <!-- #1 -->\n",
            "inline html comment before period": f"{sec}- Add X <!-- note -->. <!-- #1 -->\n",
            "non-pr html comment": f"{sec}- Add X. <!-- note -->\n",
            "hidden url in comment": f"{sec}- Add X. <!-- https://example.com -->\n",
            "two separate pr comments": f"{sec}- Add X. <!-- #1 --> <!-- #2 -->\n",
            "unspaced combined pr numbers": f"{sec}- Add X. <!-- #1#2 -->\n",
            "semicolon in combined pr comment": f"{sec}- Add X. <!-- #1; #2 -->\n",
            "zero pr number in combined comment": f"{sec}- Add X. <!-- #1 #0 -->\n",
            "leading zero pr in combined comment": f"{sec}- Add X. <!-- #1 #02 -->\n",
        }
        for name, bad_body in cases.items():
            with self.subTest(case=name):
                bad_path = self.tmp / f"bad-{name.replace(' ', '-')}.md"
                bad_path.write_text(bad_body, encoding="utf-8")
                res = self.run_offline(99, "1.0.0", "feat: add z", changelog=bad_path)
                self.assertEqual(res.returncode, 2, f"{name}: {res.stdout + res.stderr}")
                self.assertEqual(bad_path.read_text(encoding="utf-8"), bad_body)

    def test_unreadable_undecodable_and_unwritable_changelog_print_fixed_text(self):
        sentinel = "SECRET_LEAK_TOKEN"

        fake_path = self.tmp / f"patched-{sentinel}" / "CHANGELOG.md"
        perm_err = PermissionError(13, "Permission denied", str(fake_path))
        stderr_buf = io.StringIO()
        with mock.patch.object(Path, "read_text", side_effect=perm_err), \
             mock.patch.object(sys, "stderr", stderr_buf):
            with self.assertRaises(SystemExit) as ctx:
                updater.main([
                    "1", "1.0.0", "--title", "feat: add x", "--files", BS_FILE, "--changelog", str(fake_path),
                ])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("could not read --changelog", stderr_buf.getvalue())
        self.assertNotIn(sentinel, stderr_buf.getvalue())

        bad_utf8 = self.tmp / f"utf8-{sentinel}.md"
        bad_utf8.write_bytes(b"\xff\xfe")
        utf8_res = self.run_offline(1, "1.0.0", "feat: add x", changelog=bad_utf8)
        self.assertEqual(utf8_res.returncode, 2)
        self.assertIn("could not read --changelog", utf8_res.stderr)
        self.assertNotIn(sentinel, utf8_res.stdout + utf8_res.stderr)

        missing_parent = self.tmp / f"missing-{sentinel}" / "CHANGELOG.md"
        write_res = self.run_offline(1, "1.0.0", "feat: add x", changelog=missing_parent)
        self.assertEqual(write_res.returncode, 2)
        self.assertIn("could not write --changelog", write_res.stderr)
        self.assertNotIn(sentinel, write_res.stdout + write_res.stderr)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses directory mode 000")
    def test_unreadable_parent_directory_mode_000_exits_2_with_fixed_text(self):
        sentinel = "SECRET_LEAK_TOKEN"
        locked_dir = self.tmp / f"locked-{sentinel}"
        locked_dir.mkdir()
        target = locked_dir / "CHANGELOG.md"
        target.write_text("# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Add x. <!-- #1 -->\n", encoding="utf-8")
        locked_dir.chmod(0o000)
        self.addCleanup(locked_dir.chmod, 0o700)

        res = self.run_offline(2, "1.0.0", "feat: add y", changelog=target)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("could not read --changelog", res.stderr)
        self.assertNotIn(sentinel, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
