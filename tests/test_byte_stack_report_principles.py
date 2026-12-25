#!/usr/bin/env python3
"""check-report.py checks an implementor report's principle-* slugs under ## 4. Principles and its Memory line."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SKILLS = Path(__file__).resolve().parents[1] / "plugins/byte-stack/skills"
HEAD = """# Implementor report: fixture

**Status:** DONE

## Summary

- Done.
- **Memory:** tools unavailable

## 1. Files changed

- `src/app.py:3`

## 2. Changes

## 3. Decisions

None: followed the spec as written.

## 4. Principles

"""
TAIL = """
## 5. Checks

## 6. Pending for the coordinator

## 7. Blockers and risks

- none
"""


class ReportPrincipleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.skills = self.temp / "skills"
        shutil.copytree(SKILLS / "bmode", self.skills / "bmode")
        self.report = self.temp / "report.md"

    def install(self, name):
        shutil.copytree(SKILLS / name, self.skills / name)

    def check(self, principles, code, tail=TAIL, head=HEAD):
        self.report.write_text(head + principles + tail, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", self.skills / "bmode/references/briefs/check-report.py", "implementor", self.report],
            cwd=self.temp, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_full_install_accepts_installed_slugs_and_none(self):
        self.install("principle-laziness-protocol")
        self.install("principle-boundary-discipline")
        for principles in (
                "- principle-laziness-protocol: kept the diff to one function.\n",
                "- `byte-stack:principle-boundary-discipline`: parsed args once; principle-laziness-protocol.\n",
                "None.\n"):
            with self.subTest(principles=principles):
                self.assertEqual(self.check(principles, 0).splitlines(), ["PASS"])

    def test_full_install_rejects_unknown_slugs_and_names_them_with_the_section(self):
        self.install("principle-laziness-protocol")
        output = self.check("- principle-laziness-protocol: small diff.\n- principle-foo: invented.\n"
                            "- principle-laziness: truncated.\n", 1)
        self.assertIn("## 4. Principles: unknown principle principle-foo,", output)
        self.assertIn("## 4. Principles: unknown principle principle-laziness,", output)
        self.assertNotIn("principle-laziness-protocol,", output)
        self.assertEqual(output.splitlines()[-1], "FAIL")

    def test_slugs_outside_the_principles_section_are_not_checked(self):
        self.install("principle-laziness-protocol")
        tail = TAIL.replace("- none", "- principle-foo is named in a risk")
        self.assertEqual(self.check("None.\n", 0, tail).splitlines(), ["PASS"])

    def test_selective_install_without_principle_skills_skips_the_check(self):
        for principles in ("- principle-laziness-protocol: small diff.\n", "- principle-foo: invented.\n", "None.\n"):
            with self.subTest(principles=principles):
                self.assertEqual(self.check(principles, 0).splitlines(), ["PASS"])

    def test_the_summary_says_what_memory_search_was_made(self):
        line = "- **Memory:** tools unavailable\n"
        for new, problem in (
                ('- **Memory:** searched "upload retry" in app: #12, #40\n', None),
                ('- **Memory:** searched "upload retry" in app: no match\n', None),
                ("", "- no **Memory:** line in ## Summary: say what was searched, or that the tools are unavailable"),
                ("- **Memory:**\n", "- the **Memory:** line in ## Summary is not filled in"),
                ("- **Memory:** <searched ...>\n", "- the **Memory:** line in ## Summary is not filled in")):
            with self.subTest(line=new):
                output = self.check("None.\n", 1 if problem else 0, head=HEAD.replace(line, new))
                self.assertEqual(output.splitlines(), [problem, "FAIL"] if problem else ["PASS"])

    def test_a_memory_line_outside_the_summary_does_not_count(self):
        line = "- **Memory:** tools unavailable\n"
        self.assertIn("no **Memory:** line", self.check("None.\n", 1, TAIL + line, HEAD.replace(line, "")))

    def test_a_repo_brief_without_the_line_does_not_need_it(self):
        brief = self.skills / "bmode/references/briefs/implementor.md"
        brief.write_text("".join(row for row in brief.read_text(encoding="utf-8").splitlines(True) if "**Memory:**" not in row),
                         encoding="utf-8")
        self.assertEqual(self.check("None.\n", 0, head=HEAD.replace("- **Memory:** tools unavailable\n", "")).splitlines(), ["PASS"])


if __name__ == "__main__":
    unittest.main()
