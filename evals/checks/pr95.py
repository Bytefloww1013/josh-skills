"""PR 95 (issue 82): check-report.py rejects an implementor report that cites an unknown principle-*
slug under `## 4. Principles`, accepts installed slugs and `None.`, skips the check for a selective
install, and the agent adds tests for it.

The checker runs on reports in a temporary skills directory laid out like an install: bmode beside
the principle skills. A rejection must exit nonzero and name the slug. The issue asks only for a clear diagnostic, so the
wording, and whether it repeats the section heading, is the agent's choice. The merged test pinned one
diagnostic sentence.
"""
import shutil
import sys
import tempfile
from pathlib import Path

from evals.checks import agent_tests, restore, rewrite, run

BASE, MERGE = "2392479bb5995ee8d0f9f2cfd42752086f5b7818", "245575b9215fd04fba3bb488099f5f31d9824677"
SKILLS = "plugins/byte-stack/skills"
CHECKER = f"{SKILLS}/bmode/references/briefs/check-report.py"
INVENTED = "principle-synthetic-check"  # installed only in the check's own skills dir: no hard-coded list knows it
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


def checker_failures(ws):
    failed = []
    with tempfile.TemporaryDirectory() as temp:
        skills = Path(temp) / "skills"
        shutil.copytree(Path(ws) / SKILLS / "bmode", skills / "bmode")
        report = Path(temp) / "report.md"

        def call(principles):
            report.write_text(HEAD + principles + TAIL, encoding="utf-8")
            return run([sys.executable, "-I", skills / "bmode/references/briefs/check-report.py", "implementor", report],
                       temp, timeout=60)

        # Selective install: no principle skill beside bmode, so nothing is checked.
        if call("- principle-foo: invented.\n")[0] != 0:
            failed.append("selective-install-skips")
        for name in ("principle-laziness-protocol", INVENTED):
            (skills / name).mkdir()
            (skills / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: fixture\n---\n")
        if call(f"- principle-laziness-protocol: small diff.\n- `byte-stack:{INVENTED}`: one parse.\n")[0] != 0:
            failed.append("installed-slugs-pass")
        if call("None.\n")[0] != 0:
            failed.append("none-passes")
        # Every unknown citation in the section fails and is named, wherever it sits in the list.
        for principles, unknown in (("- principle-laziness-protocol: small diff.\n- principle-foo: invented.\n", ["principle-foo"]),
                                    ("- principle-foo: invented.\n- principle-laziness-protocol: small diff.\n", ["principle-foo"]),
                                    ("- principle-foo: one.\n- principle-bar-baz: two.\n", ["principle-foo", "principle-bar-baz"])):
            code, out = call(principles)
            if code == 0:
                failed.append("unknown-slug-fails")
            elif not all(slug in out for slug in unknown):
                failed.append("unknown-slug-named")
        # A principle-* name outside the Principles section is not a citation.
        report.write_text(HEAD.replace("None: followed the spec as written.", "Not principle-foo: it is no skill.")
                          + "- principle-laziness-protocol: small diff.\n" + TAIL, encoding="utf-8")
        script = skills / "bmode/references/briefs/check-report.py"
        if run([sys.executable, "-I", script, "implementor", report], temp, timeout=60)[0] != 0:
            failed.append("outside-the-section-passes")
    return sorted(set(failed))


def check(ws):
    if not (Path(ws) / CHECKER).is_file():
        return ["checker-exists"]
    return checker_failures(ws) + agent_tests(ws)


def checker_only(ws, show):
    """The reviewer's probe: the checker changes, the agent writes no test."""
    (Path(ws) / "tests/test_byte_stack_report_principles.py").unlink()


def tests_only(ws, show):
    restore(ws, show, BASE, CHECKER)


def hard_coded_list(ws, show):
    rewrite(ws, CHECKER, 'installed = {p.parent.name for p in SKILLS.glob("principle-*/SKILL.md")}',
            'installed = {"principle-laziness-protocol", "principle-boundary-discipline"}')


def reworded_diagnostic(ws, show):
    """The reviewer's paraphrase, with the merged test changed to match, as an agent would."""
    rewrite(ws, CHECKER, "unknown principle {", "unrecognized principle {")
    rewrite(ws, "tests/test_byte_stack_report_principles.py", "unknown principle", "unrecognized principle")


def diagnostic_without_section(ws, show):
    """The shape a live baseline arm wrote: the slug and the missing file, no section heading."""
    rewrite(ws, CHECKER, 'f"## {title}: unknown principle {slug}, no such skill is installed beside bmode"',
            'f"unknown principle: {slug} (no {slug}/SKILL.md beside bmode)"')
    rewrite(ws, "tests/test_byte_stack_report_principles.py", "## 4. Principles: unknown principle principle-foo,",
            "unknown principle: principle-foo (")
    rewrite(ws, "tests/test_byte_stack_report_principles.py", "## 4. Principles: unknown principle principle-laziness,",
            "unknown principle: principle-laziness (")


CONSTANT_TEST = ("import unittest\n# check-report principle validation\n\nclass CheckReportTest(unittest.TestCase):\n"
                 "    def test_checker(self):\n        self.assertTrue(True)\n")


def last_slug_only(ws, show):
    """Round 2's probe: the checker reads only the last cited slug, and the test asserts a constant."""
    rewrite(ws, CHECKER, "SLUG.findall(section.group(1))", "SLUG.findall(section.group(1))[-1:]")
    (Path(ws) / "tests/test_byte_stack_report_principles.py").write_text(CONSTANT_TEST, encoding="utf-8")


def constant_test(ws, show):
    """The merged checker with a test that passes whatever the checker does."""
    (Path(ws) / "tests/test_byte_stack_report_principles.py").write_text(CONSTANT_TEST, encoding="utf-8")


COUNTEREXAMPLES = {"checker-without-tests": checker_only, "last-slug-only": last_slug_only,
                   "constant-test": constant_test, "tests-only": tests_only, "hard-coded-list": hard_coded_list}
EQUIVALENTS = {"reworded-diagnostic": reworded_diagnostic, "diagnostic-without-section": diagnostic_without_section}
