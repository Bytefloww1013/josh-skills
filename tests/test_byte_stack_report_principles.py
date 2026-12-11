#!/usr/bin/env python3
"""check-report.py checks the principle-* slugs an implementor report cites under ## 4. Principles."""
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

    def check(self, principles, code, tail=TAIL):
        self.report.write_text(HEAD + principles + tail, encoding="utf-8")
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


if __name__ == "__main__":
    unittest.main()
