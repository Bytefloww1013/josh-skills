"""Run from any directory with python3 tests/test_byte_stack_skill_instructions.py.

Checks instructions in the byte-stack Markdown files that an agent follows word for word.
"""
from __future__ import annotations

from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/byte-stack"
SKILLS = PLUGIN / "skills"
ARCHITECT = SKILLS / "architect"

# A `check-report` with a role or `--summary`, and then the end of the command or another flag in place of a report.
NO_REPORT = re.compile(r"check-report +(?!--help)[\w<>-]+(?= *(?:`|$|[|;&>]|\d>)| +-)", re.M)

# The end of a sentence, or a line break that starts a new Markdown block. Any other line break wraps a sentence.
SENTENCE_BREAK = re.compile(r"(?<=\.)\s+|\n\s*(?=\n|[-*>] |#+ |\||```|\d+\. )")

DECIDER_REPORT = """# Decider report: q1

**Status:** COMPLETE

## Summary

- **Status:** COMPLETE
- **Recommended:** Keep the cache
- **Proof:** `src/app.py:12`
- **Next:** Should the cache stay?

## 1. Answers

1. **(Recommended)** Keep the cache. Proof: `src/app.py:12`: "cache = {}"
2. Remove the cache. Proof: **unbacked**

## 2. Gaps

- none
"""


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class CheckReportCommandTests(unittest.TestCase):
    def test_every_command_names_its_report(self):
        for path in sorted(PLUGIN.rglob("*.md")):
            text = read(path)
            for match in NO_REPORT.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                self.fail(f"{path.relative_to(PLUGIN)}:{line}: `{match.group()}` has no report path")

    def test_the_pattern_tells_a_missing_report_from_a_given_one(self):
        for command in (
            "`check-report reviewer`",
            "`byte-stack check-report --summary`",
            "`byte-stack check-report <role>`",
            "`byte-stack check-report reviewer --json`",
            "`byte-stack check-report reviewer 2>&1`",
            "```text\nbyte-stack check-report reviewer\n```",
            "```sh\nbyte-stack check-report reviewer | head\n```",
        ):
            with self.subTest(command):
                self.assertRegex(command, NO_REPORT)
        for command in (
            "`byte-stack check-report` refuses an empty report",
            "`byte-stack check-report --help`",
            "`byte-stack check-report --summary <report.md>`",
            "`byte-stack check-report claims-refuter <body file>.refuter.md`",
            '`cd "<worktree>" && byte-stack check-report reviewer "<report.md>"`',
        ):
            with self.subTest(command):
                self.assertNotRegex(command, NO_REPORT)

    def test_the_gen_issue_command_accepts_a_valid_decider_report(self):
        skill = read(SKILLS / "gen-issue/SKILL.md")
        command = re.search(r"`(sh [^`]*check-report gen-issue-decider[^`]*)`", skill).group(1)
        self.assertIn("to `<RUN_DIR>/decider-report.md`", skill)
        with tempfile.TemporaryDirectory(prefix="run folder ") as run_dir:
            filled = command.replace("<bmode directory>", str(SKILLS / "bmode")).replace("<RUN_DIR>", run_dir)
            report = Path(run_dir, "decider-report.md")
            for text, expected in ((DECIDER_REPORT, 0), (DECIDER_REPORT.replace("app.py:12", "app.py"), 1)):
                report.write_text(text, encoding="utf-8")
                result = subprocess.run(shlex.split(filled), capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
            report.unlink()
            self.assertEqual(subprocess.run(shlex.split(filled), capture_output=True).returncode, 2)
        self.assertIn("Use the report in step 3 only when the check exits 0.", skill)
        self.assertIn("take your own answers through step 3 too.", skill)


class ReadingScopeTests(unittest.TestCase):
    def test_an_issue_queue_child_reads_the_refuter_rules(self):
        brief = read(SKILLS / "issue-queue/references/child-brief.md")
        scope = re.search(r"Read only what a step needs:.*", brief).group()
        self.assertIn('"Judgement claims"', scope)
        self.assertIn("\n## Judgement claims\n", read(SKILLS / "bmode/references/claims.md"))

    def test_the_architect_files_give_each_reviewer_the_brief(self):
        for path in sorted(ARCHITECT.rglob("*.md")):
            for sentence in (" ".join(part.split()) for part in SENTENCE_BREAK.split(read(path))):
                if re.search(r"(?i)\breviewers?\b.{0,12}\b(?:read|see|get)s? only\b|\breviewers? only:|no other context", sentence):
                    self.assertRegex(sentence, r"plan(?: file)?(?:,| and) `brief\.md`|`brief\.md` and (?:the|your) plan", path.name)
        re_review = re.search(r".*\*\*Re-review.*", read(ARCHITECT / "references/review-and-pick.md")).group()
        self.assertIn("`brief.md`", re_review)
        reported = re.findall(r"- The paths to `final-plan\.md`.*", read(ARCHITECT / "SKILL.md"))
        self.assertEqual(len(reported), 2)
        for paths in reported:
            self.assertIn("`brief.md`", paths)


if __name__ == "__main__":
    unittest.main()
