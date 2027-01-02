#!/usr/bin/env python3
"""byte-stack check-report checks an implementor report's principle-* slugs under ## 4. Principles and its Memory line."""
from pathlib import Path
import shutil
import subprocess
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

    def check(self, principles, code, tail=TAIL, head=HEAD):
        self.report.write_text(head + principles + tail, encoding="utf-8")
        result = subprocess.run(
            ["/bin/sh", self.skills / "bmode/bin/launch.sh", "byte-stack", "check-report", "implementor", self.report],
            cwd=self.temp, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_bundled_slugs_and_none_are_accepted(self):
        for principles in (
                "- principle-laziness-protocol: kept the diff to one function.\n",
                "- `principle-boundary-discipline`: parsed args once; principle-laziness-protocol.\n",
                "None.\n"):
            with self.subTest(principles=principles):
                self.assertEqual(self.check(principles, 0).splitlines(), ["PASS"])

    def test_unknown_slugs_are_rejected_with_the_name_of_the_section(self):
        output = self.check("- principle-laziness-protocol: small diff.\n- principle-foo: invented.\n"
                            "- principle-laziness: truncated.\n", 1)
        self.assertIn("## 4. Principles: unknown principle principle-foo,", output)
        self.assertIn("## 4. Principles: unknown principle principle-laziness,", output)
        self.assertNotIn("principle-laziness-protocol,", output)
        self.assertEqual(output.splitlines()[-1], "FAIL")

    def test_slugs_outside_the_principles_section_are_not_checked(self):
        tail = TAIL.replace("- none", "- principle-foo is named in a risk")
        self.assertEqual(self.check("None.\n", 0, tail).splitlines(), ["PASS"])

    def test_only_a_markdown_card_makes_a_principle_known(self):
        cards = self.skills / "bmode/references/principles"
        (cards / "principle-notes.txt").write_text("x\n", encoding="utf-8")
        (cards / "principle-folder.md").mkdir()
        (self.skills / "principle-old/").mkdir()
        (self.skills / "principle-old/SKILL.md").write_text("# Old\n", encoding="utf-8")
        output = self.check("- principle-notes, principle-folder and principle-old.\n", 1)
        for name in ("principle-notes", "principle-folder", "principle-old"):
            self.assertIn(f"unknown principle {name},", output)

    def test_a_copy_without_principle_cards_skips_the_check(self):
        shutil.rmtree(self.skills / "bmode/references/principles")
        for principles in ("- principle-laziness-protocol: small diff.\n", "- principle-foo: invented.\n", "None.\n"):
            with self.subTest(principles=principles):
                self.assertEqual(self.check(principles, 0).splitlines(), ["PASS"])

    def test_the_summary_says_what_memory_search_was_made(self):
        for value, valid in (
                ('searched "upload retry" in app: #12, #40', True),
                ('searched "upload retry" in app: no match; searched "upload" in hub: #7', True),
                ("search failed: the worker did not answer", True),
                ("Tools unavailable (claude-mem is not installed)", True),
                ('`searched "Map<K,V> cache" in app: #12 (old -> new path)`', True),
                ("", False), ("-", False), ("none", False), ("TODO", False), ("skipped", False),
                ('searched "upload retry" in app:', False),
                ('searched "<query>" in <project>: ids used, or no match', False),
                ('searched "<query>" in <project>: <ids used, or no match> | tools unavailable | search failed: <reason>', False)):
            with self.subTest(value=value):
                output = self.check("None.\n", 0 if valid else 1, head=HEAD.replace("tools unavailable", value))
                self.assertEqual(output.splitlines()[-1], "PASS" if valid else "FAIL")
                self.assertEqual("the **Memory:** line in ## Summary has no valid answer" in output, not valid)

    def test_scout_and_implementor_briefs_ask_for_the_search_and_the_line(self):
        briefs = SKILLS / "bmode/references/briefs"
        for role in ("scout", "implementor"):
            with self.subTest(role=role):
                rules, report = (briefs / f"{role}.md").read_text(encoding="utf-8").split("\n## Report\n")
                self.assertIn("\n2. **Memory first.**", rules)
                self.assertIn("not a worktree folder's name", rules)
                self.assertIn("Always pass `project`", rules)
                self.assertIn("\n- **Memory:** ", report.split("\n## Summary\n", 1)[1].split("\n## ", 1)[0])
        self.assertIn("**Memory is a claim.**", (briefs / "reviewer.md").read_text(encoding="utf-8").split("\n## Report\n")[0])

    def test_a_memory_line_outside_the_summary_does_not_count(self):
        line = "- **Memory:** tools unavailable\n"
        self.assertIn("no **Memory:** line", self.check("None.\n", 1, TAIL + line, HEAD.replace(line, "")))

    def test_a_brief_without_the_line_in_its_summary_does_not_need_it(self):
        brief = self.skills / "bmode/references/briefs/implementor.md"
        rows = brief.read_text(encoding="utf-8").splitlines(True)
        memory = next(row for row in rows if "**Memory:**" in row)
        text = "".join(row for row in rows if row != memory)
        brief.write_text(text.replace("## 7. Blockers and risks\n", "## 7. Blockers and risks\n\n" + memory), encoding="utf-8")
        self.assertEqual(self.check("None.\n", 0, head=HEAD.replace("- **Memory:** tools unavailable\n", "")).splitlines(), ["PASS"])

    def test_checks_table_passes_with_and_without_the_unhappy_path_row(self):
        base_rows = (
            "| Check | Command | Exit | Decisive output |\n"
            "| --- | --- | --- | --- |\n"
            "| Focused checks | `python3 -m unittest` | 0 | OK |\n"
            "| Acceptance checks | `bash scripts/verify.sh` | 0 | PASS |\n"
        )
        with_row = base_rows + (
            "| Error, empty, retry and concurrent paths | `python3 -m unittest` | 0 "
            "| error: exit 1; empty: exit 0; retry: idempotent; concurrent: single-process CLI |\n"
        )
        one_line = base_rows + (
            "| Error, empty, retry and concurrent paths | none | | no behavior changed |\n"
        )
        for label, body in (("without row", base_rows), ("with row", with_row), ("one-line non-behavioral", one_line)):
            with self.subTest(label=label):
                tail = TAIL.replace("## 5. Checks\n", f"## 5. Checks\n\n{body}")
                self.assertEqual(self.check("None.\n", 0, tail).splitlines(), ["PASS"])


if __name__ == "__main__":
    unittest.main()
