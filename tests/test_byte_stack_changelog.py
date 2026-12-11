"""Run from any directory with python3 tests/test_byte_stack_changelog.py.

Covers plugins/byte-stack/CHANGELOG.md format rules (including synthetic negative cases) and
plugins/byte-stack/scripts/update_changelog.py (new entries, prepending, idempotency, skipping
non-byte-stack and unmerged PRs, refusing an 11th bullet, offline and fake-gh modes, and
fixed-text boundary validation). Never touches the network.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = ROOT / "plugins/byte-stack/CHANGELOG.md"
SCRIPT = ROOT / "plugins/byte-stack/scripts/update_changelog.py"

SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
PR_COMMENT_RE = re.compile(r"\s+<!--\s*#[1-9][0-9]*\s*-->\Z")
LINK_RE = re.compile(r"https?://|\[[^\]]+\]\([^)]*\)|\[[^\]]+\]\[[^\]]*\]|<https?://[^>]+>", re.IGNORECASE)
MULTI_SENTENCE_RE = re.compile(r"[.!?]\s+\S")

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_CALLS"
if [ -n "$FAKE_FAIL" ]; then
  echo "$FAKE_FAIL" >&2
  exit 1
fi
cat "$FAKE_PR"
"""


def validate_changelog_format(text):
    """Independently check CHANGELOG.md against the issue #106 format contract.

    Returns a list of error strings (empty when valid).
    """
    errors = []
    lines = text.splitlines()
    if not lines:
        return ["changelog is empty"]

    first_section = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if first_section is None:
        return ["changelog has no version entry"]

    preamble = [line for line in lines[:first_section] if line.strip()]
    if len(preamble) < 2 or not preamble[0].startswith("# "):
        errors.append("changelog must start with an h1 heading and a one-line intro")
    elif len(preamble) > 2:
        errors.append("changelog intro must be a single line")

    sections = []
    seen_versions = set()
    current_version = None
    current_bullets = None

    for idx in range(first_section, len(lines)):
        line = lines[idx]
        if line.startswith("## "):
            version = line[3:].strip()
            if not SEMVER_RE.fullmatch(version):
                errors.append(f"line {idx + 1}: heading is not MAJOR.MINOR.PATCH: {line!r}")
            elif version in seen_versions:
                errors.append(f"line {idx + 1}: duplicate version heading {version}")
            seen_versions.add(version)
            current_version = version
            current_bullets = []
            sections.append((version, current_bullets))
            continue

        if not line.strip():
            continue

        if line.startswith("- "):
            current_bullets.append((idx + 1, line))
            continue

        errors.append(f"line {idx + 1}: unexpected non-bullet or sub-bullet line: {line!r}")

    parsed_versions = []
    for version, bullets in sections:
        if SEMVER_RE.fullmatch(version):
            parsed_versions.append(tuple(int(part) for part in version.split(".")))

        if not (1 <= len(bullets) <= 10):
            errors.append(f"version {version}: expected 1 to 10 bullets, got {len(bullets)}")

        for line_no, raw_line in bullets:
            visible = PR_COMMENT_RE.sub("", raw_line)
            body = visible[2:]
            if not body or body != body.strip():
                errors.append(f"line {line_no}: bullet has empty or padded text")
                continue
            if "<!--" in body or "-->" in body:
                errors.append(f"line {line_no}: bullet contains unexpected HTML comment")
            if LINK_RE.search(body):
                errors.append(f"line {line_no}: bullet contains a link or URL")
            if not body.endswith(".") or body.endswith(".."):
                errors.append(f"line {line_no}: bullet must end with a single period")
            if MULTI_SENTENCE_RE.search(body):
                errors.append(f"line {line_no}: bullet contains more than one sentence")

    for prev, curr in zip(parsed_versions, parsed_versions[1:]):
        if prev <= curr:
            errors.append(f"versions are not ordered newest-first: {prev} before {curr}")

    return errors


class RealChangelogFormatTests(unittest.TestCase):
    def test_real_changelog_follows_format_and_has_1_0_0_entry(self):
        self.assertTrue(CHANGELOG.is_file(), f"missing {CHANGELOG}")
        text = CHANGELOG.read_text(encoding="utf-8")
        self.assertEqual(validate_changelog_format(text), [])
        self.assertIn("## 1.0.0\n", text)
        for pr_num in (98, 99, 109, 110):
            self.assertIn(f"<!-- #{pr_num} -->", text)

    def test_readme_points_to_changelog(self):
        readme = (ROOT / "plugins/byte-stack/README.md").read_text(encoding="utf-8")
        self.assertIn("(CHANGELOG.md)", readme)

    def test_format_validator_accepts_dots_in_filenames_and_versions(self):
        valid = (
            "# Changelog\n\n"
            "One-line intro.\n\n"
            "## 1.1.0\n\n"
            "- Validates cited principle slugs in check-report.py. <!-- #95 -->\n\n"
            "## 1.0.0\n\n"
            "- Updates manifest defaults to 1.0.0. <!-- #90 -->\n"
        )
        self.assertEqual(validate_changelog_format(valid), [])

    def test_format_validator_rejects_negative_cases(self):
        ten_bullets = "\n".join(f"- Adds feature {i}. <!-- #{i} -->" for i in range(1, 11))
        eleven_bullets = "\n".join(f"- Adds feature {i}. <!-- #{i} -->" for i in range(1, 12))
        cases = {
            "empty file": "",
            "missing version heading": "# Changelog\n\nIntro only.\n",
            "missing intro": "# Changelog\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n",
            "multi-line intro": "# Changelog\n\nLine one.\nLine two.\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n",
            "non-semver heading with v prefix": "# Changelog\n\nIntro.\n\n## v1.0.0\n\n- Adds X. <!-- #1 -->\n",
            "non-semver heading text": "# Changelog\n\nIntro.\n\n## Unreleased\n\n- Adds X. <!-- #1 -->\n",
            "duplicate version heading": (
                "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n\n"
                "## 1.0.0\n\n- Adds Y. <!-- #2 -->\n"
            ),
            "versions out of order": (
                "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n\n"
                "## 1.1.0\n\n- Adds Y. <!-- #2 -->\n"
            ),
            "zero bullets in entry": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n## 0.9.0\n\n- Adds X. <!-- #1 -->\n",
            "eleven bullets in entry": f"# Changelog\n\nIntro.\n\n## 1.0.0\n\n{eleven_bullets}\n",
            "indented sub-bullet": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n  - Detail.\n",
            "asterisk sub-bullet": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- #1 -->\n* Detail.\n",
            "subheading inside entry": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n### Added\n\n- Adds X. <!-- #1 -->\n",
            "summary paragraph inside entry": "# Changelog\n\nIntro.\n\n## 1.0.0\n\nSummary text.\n\n- Adds X. <!-- #1 -->\n",
            "two sentences in one bullet": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. Fixes Y. <!-- #1 -->\n",
            "exclamation then second sentence": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X! Fixes Y. <!-- #1 -->\n",
            "missing trailing period": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X <!-- #1 -->\n",
            "double period at end": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X.. <!-- #1 -->\n",
            "markdown link": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds [X](https://example.com). <!-- #1 -->\n",
            "reference link": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds [X][1]. <!-- #1 -->\n",
            "bare url": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds https://example.com. <!-- #1 -->\n",
            "autolink": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds <https://example.com>. <!-- #1 -->\n",
            "non-pr html comment": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- note -->\n",
            "hidden url in comment": "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds X. <!-- https://example.com -->\n",
        }
        self.assertEqual(validate_changelog_format(f"# Changelog\n\nIntro.\n\n## 1.0.0\n\n{ten_bullets}\n"), [])
        for name, sample in cases.items():
            with self.subTest(case=name):
                self.assertTrue(validate_changelog_format(sample), f"expected failure for {name}")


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

    def write_fake_pr(self, title, files, state="MERGED", merged_at="2026-12-11T17:00:00Z"):
        payload = {
            "title": title,
            "files": [{"path": p} for p in files],
            "mergedAt": merged_at,
            "state": state,
        }
        self.pr_json.write_text(json.dumps(payload), encoding="utf-8")

    def test_new_entry_prepend_and_new_version_at_top(self):
        r1 = self.run_script(
            "10", "1.0.0",
            "--title", "feat(byte-stack): add stripped-context review packets",
            "--files", "plugins/byte-stack/skills/council-review/SKILL.md",
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertFalse(self.calls.exists(), "offline mode must not call gh")

        r2 = self.run_script(
            "11", "1.0.0",
            "--title", "fix(byte-stack): the claims gate for PR-create wrapper scripts",
            "--files", "plugins/byte-stack/hooks/claims-guard.py",
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

        r3 = self.run_script(
            "12", "1.1.0",
            "--title", "feat(byte-stack): strip author context from implementor briefs",
            "--files", "plugins/byte-stack/skills/bmode/references/briefs/fill-brief.py",
        )
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)

        text = self.changelog.read_text(encoding="utf-8")
        self.assertEqual(validate_changelog_format(text), [])
        self.assertLess(text.index("## 1.1.0"), text.index("## 1.0.0"))
        self.assertLess(
            text.index("- Fixes the claims gate for PR-create wrapper scripts. <!-- #11 -->"),
            text.index("- Adds stripped-context review packets. <!-- #10 -->"),
        )
        self.assertIn("- Strips author context from implementor briefs. <!-- #12 -->", text)
        self.assertFalse(self.calls.exists(), "offline mode must not call gh")

    def test_title_to_sentence_conversions(self):
        cases = [
            (1, "feat(byte-stack): add X", "Adds X."),
            (2, "fix(byte-stack): fix the claims gate", "Fixes the claims gate."),
            (3, "fix(byte-stack): the claims gate", "Fixes the claims gate."),
            (4, "fix(byte-stack): keep private names out of the handoff guard",
             "Keeps private names out of the handoff guard."),
            (5, "fix(byte-stack): crash on empty config", "Fixes crash on empty config."),
            (6, "feat(byte-stack)!: drop legacy format", "Drops legacy format."),
            (7, "refactor(byte-stack): verify hook output (#7)", "Verifies hook output."),
            (8, "docs(byte-stack): changelog guide", "Documents changelog guide."),
            (9, "feat(byte-stack): PR-create hook support", "Adds PR-create hook support."),
        ]
        for pr_num, title, expected in cases:
            with self.subTest(title=title):
                path = self.tmp / f"cl-{pr_num}.md"
                res = self.run_script(
                    str(pr_num), "1.0.0", "--title", title,
                    "--files", "plugins/byte-stack/README.md",
                    changelog=path,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                text = path.read_text(encoding="utf-8")
                self.assertEqual(validate_changelog_format(text), [])
                self.assertIn(f"- {expected} <!-- #{pr_num} -->", text)

    def test_idempotency_leaves_file_byte_identical(self):
        first = self.run_script(
            "42", "1.0.0",
            "--title", "feat(byte-stack): add changelog updater",
            "--files", "plugins/byte-stack/scripts/update_changelog.py",
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = self.changelog.read_bytes()

        second = self.run_script(
            "42", "1.0.0",
            "--title", "feat(byte-stack): add changelog updater",
            "--files", "plugins/byte-stack/scripts/update_changelog.py",
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("Unchanged", second.stdout)
        self.assertEqual(self.changelog.read_bytes(), before)

        # Even under a different version, the same PR is not duplicated.
        third = self.run_script(
            "42", "1.1.0",
            "--title", "feat(byte-stack): add changelog updater",
            "--files", "plugins/byte-stack/scripts/update_changelog.py",
        )
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertIn("Unchanged", third.stdout)
        self.assertEqual(self.changelog.read_bytes(), before)

    def test_skips_non_byte_stack_prs(self):
        cases = (
            ("unrelated files", ["--files", "README.md", "tests/perf/scan.py"]),
            ("sibling prefix hostile neighbour", ["--files", "plugins/byte-stack-extra/README.md"]),
            ("nested path hostile neighbour", ["--files", "archive/plugins/byte-stack/README.md"]),
            ("bare directory prefix hostile neighbour", ["--files", "plugins/byte-stack/"]),
            ("empty file list", ["--files"]),
        )
        for name, files_args in cases:
            with self.subTest(case=name):
                res = self.run_script("50", "1.0.0", "--title", "fix(perf): adjust wait", *files_args)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Skipped PR #50", res.stdout)
                self.assertFalse(self.changelog.exists())

    def test_skips_unmerged_prs(self):
        for state in ("OPEN", "CLOSED", "open"):
            with self.subTest(state=state):
                res = self.run_script(
                    "51", "1.0.0",
                    "--title", "feat(byte-stack): add draft work",
                    "--files", "plugins/byte-stack/README.md",
                    "--state", state,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("Skipped PR #51", res.stdout)
                self.assertIn("not merged", res.stdout)
                self.assertFalse(self.changelog.exists())

    def test_refuses_eleventh_bullet_without_modifying_file(self):
        for n in range(1, 11):
            res = self.run_script(
                str(n), "1.0.0",
                "--title", f"feat(byte-stack): add item {n}",
                "--files", "plugins/byte-stack/README.md",
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        before = self.changelog.read_bytes()

        # Re-running an already-recorded PR at 10 bullets stays idempotent and exits 0.
        repeat = self.run_script(
            "5", "1.0.0",
            "--title", "feat(byte-stack): add item 5",
            "--files", "plugins/byte-stack/README.md",
        )
        self.assertEqual(repeat.returncode, 0, repeat.stdout + repeat.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

        # An 11th distinct PR is refused with exit 1 and leaves the file unchanged.
        eleventh = self.run_script(
            "11", "1.0.0",
            "--title", "feat(byte-stack): add item 11",
            "--files", "plugins/byte-stack/README.md",
        )
        self.assertEqual(eleventh.returncode, 1, eleventh.stdout + eleventh.stderr)
        self.assertIn("10 bullets", eleventh.stderr)
        self.assertEqual(self.changelog.read_bytes(), before)

        # Starting a new version still works when 1.0.0 is full.
        next_ver = self.run_script(
            "11", "1.1.0",
            "--title", "feat(byte-stack): add item 11",
            "--files", "plugins/byte-stack/README.md",
        )
        self.assertEqual(next_ver.returncode, 0, next_ver.stdout + next_ver.stderr)
        self.assertEqual(validate_changelog_format(self.changelog.read_text(encoding="utf-8")), [])

    def test_online_mode_uses_gh_pr_view_and_handles_skip_and_errors(self):
        self.write_fake_pr(
            "feat(byte-stack): add changelog automation",
            ["plugins/byte-stack/scripts/update_changelog.py", "tests/test_byte_stack_changelog.py"],
        )
        res = self.run_script("106", "1.1.0", "--repo", "Bytefloww1013/josh-skills")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            calls,
            ["pr view 106 --json title,files,mergedAt,state --repo Bytefloww1013/josh-skills"],
        )
        self.assertIn("- Adds changelog automation. <!-- #106 -->", self.changelog.read_text(encoding="utf-8"))

        # Unmerged PR via gh (mergedAt null) is skipped.
        self.write_fake_pr("feat(byte-stack): add wip", ["plugins/byte-stack/README.md"], state="MERGED", merged_at=None)
        unmerged = self.run_script("107", "1.1.0")
        self.assertEqual(unmerged.returncode, 0, unmerged.stdout + unmerged.stderr)
        self.assertIn("Skipped PR #107", unmerged.stdout)

        # Non-byte-stack PR via gh is skipped.
        self.write_fake_pr("fix(perf): tune scan", ["tests/perf/scan.py"])
        other = self.run_script("108", "1.1.0")
        self.assertEqual(other.returncode, 0, other.stdout + other.stderr)
        self.assertIn("Skipped PR #108", other.stdout)

        # gh failure exits 2 with fixed text and never leaks stderr content.
        fail_env = {**self.env, "FAKE_FAIL": "gh error with SECRET_LEAK_TOKEN"}
        failed = self.run_script("109", "1.1.0", env=fail_env)
        self.assertEqual(failed.returncode, 2)
        self.assertNotIn("SECRET_LEAK_TOKEN", failed.stdout + failed.stderr)

        # Malformed JSON from gh exits 2 with fixed text.
        self.pr_json.write_text("{not json SECRET_LEAK_TOKEN", encoding="utf-8")
        bad_json = self.run_script("110", "1.1.0")
        self.assertEqual(bad_json.returncode, 2)
        self.assertNotIn("SECRET_LEAK_TOKEN", bad_json.stdout + bad_json.stderr)

    def test_bad_arguments_and_hostile_inputs_exit_nonzero_with_fixed_text(self):
        sentinel = "SECRET_LEAK_TOKEN"
        cases = (
            ("zero pr", ["0", "1.0.0", "--title", "feat: add x"]),
            ("negative pr", ["-1", "1.0.0", "--title", "feat: add x"]),
            ("leading zero pr", ["01", "1.0.0", "--title", "feat: add x"]),
            ("pr with newline and sentinel", [f"1\n{sentinel}", "1.0.0", "--title", "feat: add x"]),
            ("unicode digit pr", ["1\u0662", "1.0.0", "--title", "feat: add x"]),
            ("version with v prefix", ["1", "v1.0.0", "--title", "feat: add x"]),
            ("two-part version", ["1", "1.0", "--title", "feat: add x"]),
            ("leading zero version", ["1", "01.0.0", "--title", "feat: add x"]),
            ("version with shell separator", ["1", f"1.0.0;{sentinel}", "--title", "feat: add x"]),
            ("version with newline", ["1", f"1.0.0\n{sentinel}", "--title", "feat: add x"]),
            ("bad repo format", ["1", "1.0.0", "--repo", f"bad/{sentinel};rm", "--title", "feat: add x"]),
            ("files without title", ["1", "1.0.0", "--files", f"plugins/byte-stack/{sentinel}"]),
            ("state without title", ["1", "1.0.0", "--state", "MERGED"]),
            ("invalid state", ["1", "1.0.0", "--title", "feat: add x", "--state", sentinel]),
            ("unknown flag", ["1", "1.0.0", f"--{sentinel}"]),
            ("missing version arg", ["1"]),
            ("empty title", ["1", "1.0.0", "--title", ""]),
            ("empty conventional subject", ["1", "1.0.0", "--title", "feat(byte-stack): "]),
            ("trailing exclamation in title", ["1", "1.0.0", "--title", f"feat: add {sentinel}!"]),
            ("multiline title", ["1", "1.0.0", "--title", f"feat: add x\n{sentinel}"]),
            ("html comment in title", ["1", "1.0.0", "--title", f"feat: add x <!-- {sentinel} -->"]),
            ("bare url in title", ["1", "1.0.0", "--title", f"feat: see https://example.com/{sentinel}"]),
            ("markdown link in title", ["1", "1.0.0", "--title", f"feat: add [x](https://example.com/{sentinel})"]),
            ("two sentences in title", ["1", "1.0.0", "--title", f"feat: add x. Also {sentinel}"]),
            ("newline in files path", ["1", "1.0.0", "--title", "feat: add x", "--files", f"plugins/byte-stack/a\n{sentinel}"]),
        )
        for name, args in cases:
            with self.subTest(case=name):
                res = self.run_script(*args)
                self.assertEqual(res.returncode, 2, f"{name}: {res.stdout + res.stderr}")
                self.assertNotIn(sentinel, res.stdout + res.stderr)
                self.assertFalse(self.changelog.exists())

    def test_unsafe_changelog_paths_and_malformed_existing_file(self):
        sentinel = "SECRET_LEAK_TOKEN"
        real_target = self.tmp / "real.md"
        real_target.write_text("# Changelog\n\nIntro.\n", encoding="utf-8")
        symlink_path = self.tmp / f"link-{sentinel}.md"
        symlink_path.symlink_to(real_target)

        sym_res = self.run_script(
            "1", "1.0.0", "--title", "feat: add x", changelog=symlink_path,
        )
        self.assertEqual(sym_res.returncode, 2)
        self.assertNotIn(sentinel, sym_res.stdout + sym_res.stderr)
        self.assertEqual(real_target.read_text(encoding="utf-8"), "# Changelog\n\nIntro.\n")

        dir_path = self.tmp / f"dir-{sentinel}"
        dir_path.mkdir()
        dir_res = self.run_script("1", "1.0.0", "--title", "feat: add x", changelog=dir_path)
        self.assertEqual(dir_res.returncode, 2)
        self.assertNotIn(sentinel, dir_res.stdout + dir_res.stderr)

        missing_parent = self.tmp / f"missing-{sentinel}" / "CHANGELOG.md"
        parent_res = self.run_script("1", "1.0.0", "--title", "feat: add x", changelog=missing_parent)
        self.assertEqual(parent_res.returncode, 2)
        self.assertNotIn(sentinel, parent_res.stdout + parent_res.stderr)

        for name, bad_body in (
            ("invalid heading", "# Changelog\n\nIntro.\n\n## v1.0.0\n\n- Adds x. <!-- #1 -->\n"),
            ("duplicate heading", "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds x. <!-- #1 -->\n\n## 1.0.0\n\n- Adds y. <!-- #2 -->\n"),
            ("sub-bullet", "# Changelog\n\nIntro.\n\n## 1.0.0\n\n- Adds x. <!-- #1 -->\n  - Detail.\n"),
            ("empty section", "# Changelog\n\nIntro.\n\n## 1.0.0\n"),
        ):
            with self.subTest(case=name):
                bad_path = self.tmp / f"bad-{name.replace(' ', '-')}.md"
                bad_path.write_text(bad_body, encoding="utf-8")
                res = self.run_script("9", "1.0.0", "--title", "feat: add z", changelog=bad_path)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertEqual(bad_path.read_text(encoding="utf-8"), bad_body)


if __name__ == "__main__":
    unittest.main()
